"""Profile loading and the read-only preview gate.

A profile directory holds three required files:

- ``agent-manifest.json`` — the kernel :class:`ArtifactManifest`; digests
  are verified against ``files/`` sibling content (or an accompanying
  archive via ``agent-artifact.tar.gz``).
- ``runner.json`` — host configuration: bind address, evidence directory,
  model settings, tool allowlist, shutdown token reference. Secrets are
  referenced (env var or file path), never inlined.
- ``identity.json`` — trust material mapping credentials (hashed) to
  server-side principals with ``read_only`` roles and data domains.

Any missing file, digest mismatch, unresolvable reference, or policy
violation fails startup with an error naming the offending item; the
runner never serves a partially loaded profile. The preview gate rejects
manifests declaring ``write`` or ``approval_required`` tools at startup.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import uuid
from dataclasses import dataclass, field
from decimal import InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from hecate_runtime.manifest import ArtifactManifest, ManifestError, sha256_hex, validate_manifest_dict
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .artifact_signing import (
    CONTROLLER_BACKEND_TYPE,
    DEEPAGENTS_BACKEND_TYPE,
    ArtifactAdmissionError,
    ArtifactTrustPolicy,
    VerifiedArtifact,
    manifest_backend_compat_error,
    read_artifact_json,
    verify_artifact_admission,
)
from .skill_dispatch import (
    MANAGED_SKILL_INPUT_SCHEMA,
    MANAGED_SKILL_TOOL,
    ManagedSkillBinding,
    load_managed_skill_output_schema,
)

if TYPE_CHECKING:
    from .deepagents import DeepAgentsHostConfig

PREVIEW_ROLE = "read_only"
# Without the durable profile only read tools may execute; the durable
# profile additionally admits manifest-declared ``write`` tools (the
# business API is the authorization/approval authority in standalone mode —
# SC03's "no platform approval service"). Approval-bound tools stay
# refused until step7 ships runner-side approval binding.
_PREVIEW_FORBIDDEN_PERMISSIONS = {"write", "approval_required"}
# step6c: durable waiting provides the approval-binding mechanics; the
# approval JUDGMENT stays with step7 — an approval_required tool parks
# the task into a persistent wait instead of dispatching.
_DURABLE_ALLOWED_PERMISSIONS = {"read", "write", "approval_required"}
BUILTIN_TOOL_SCHEMAS = {
    "query_inventory": {
        "type": "object",
        "required": ["domain", "sku"],
        "properties": {"domain": {"type": "string", "minLength": 1}, "sku": {"type": "string", "minLength": 1}},
    },
    # step6c builtin approval tool: dispatches never reach the business API;
    # the run parks into waiting_approval until a resume command applies.
    "submit_ticket": {
        "type": "object",
        "required": ["ticket"],
        "properties": {"ticket": {"type": "string", "minLength": 1}},
    },
    "submit_inventory_update": {
        "type": "object",
        "required": ["domain", "sku", "quantity"],
        "properties": {
            "domain": {"type": "string", "minLength": 1},
            "sku": {"type": "string", "minLength": 1},
            "quantity": {"type": "integer", "minimum": 1},
        },
    },
    # Second protected write: acceptance runs put two protected dispatches
    # in one run so the lease-renewal boundary is real (step6b).
    "submit_inventory_adjustment": {
        "type": "object",
        "required": ["domain", "sku", "quantity"],
        "properties": {
            "domain": {"type": "string", "minLength": 1},
            "sku": {"type": "string", "minLength": 1},
            "quantity": {"type": "integer", "minimum": 1},
        },
    },
}


@dataclass(frozen=True)
class LeasePolicyConfig:
    """Host-side managed lease posture (operator-controlled, config-file only).

    ``expected_policy_version`` — the operator lease policy version this
    host has adopted; a lease minted under any other version (or without
    one) is refused immediately at the gate. ``max_staleness_seconds`` —
    the local staleness window bound: offline validity is
    ``min(exp, iat + window)``, judged against trusted time.
    """

    expected_policy_version: str | None = None
    max_staleness_seconds: float | None = None


@dataclass(frozen=True)
class ControlPlaneConfig:
    """Managed-channel settings (optional overlay; step6/7 managed slice).

    All fields come from the optional ``control_plane`` block of
    ``runner.json``. Absent block = standalone mode, zero managed wiring.
    ``secret_ref`` names the trust material for the HMAC challenge and
    channel credentials; ``lease_ttl_seconds`` IS the plan's maximum stale
    window — after expiry without a successful pull, new protected actions
    stop (never falling back to local self-authorization).
    """

    base_url: str
    workspace_id: str
    trust_root: str
    host_id: str
    secret_ref: str
    issuer_domain: str
    lease_ttl_seconds: float = 120.0
    poll_interval_seconds: float = 5.0
    upload_batch: int = 100
    # Declared renewal/disconnect window (step6b): how long a multi-action
    # run's next protected dispatch waits for the channel's next pull to
    # install a fresh lease before the refusal becomes final. Keep it within
    # a small multiple of poll_interval_seconds.
    lease_refresh_wait_seconds: float = 5.0
    # Data domains managed deliveries may dispatch tools with. Empty (the
    # default) = deny-by-default: the run's existing domain check refuses
    # every domain-carrying dispatch until the operator maps a scope.
    data_domains: tuple[str, ...] = ()
    # Managed lease posture (step7 I-Cb): the operator policy version this
    # host has adopted and the local staleness window bound. Absent block =
    # step6 posture (expiry-only validation, no version check at the gate);
    # the managed profile still requires verified lease facts and trusted time.
    lease_policy: LeasePolicyConfig | None = None


def _load_lease_policy(raw: object) -> LeasePolicyConfig | None:
    """Parse the optional ``lease_policy`` posture block (step7 I-Cb)."""

    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProfileError("control_plane.lease_policy must be an object")
    unknown = set(raw) - {"policy_version", "max_staleness_seconds"}
    if unknown:
        raise ProfileError(f"control_plane.lease_policy has unknown fields: {sorted(unknown)}")
    version = raw.get("policy_version")
    if version is not None and (not isinstance(version, str) or not version.strip()):
        raise ProfileError("control_plane.lease_policy.policy_version must be a non-empty string")
    staleness = raw.get("max_staleness_seconds")
    if staleness is not None and (
        isinstance(staleness, bool)
        or not isinstance(staleness, (int, float))
        or not math.isfinite(staleness)
        or staleness <= 0
    ):
        raise ProfileError("control_plane.lease_policy.max_staleness_seconds must be a positive number")
    return LeasePolicyConfig(
        expected_policy_version=version.strip() if isinstance(version, str) else None,
        max_staleness_seconds=float(staleness) if staleness is not None else None,
    )


def _load_control_plane(data: dict, profile_dir: Path) -> ControlPlaneConfig | None:
    """Parse and validate the optional ``control_plane`` block."""

    raw = data.get("control_plane")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProfileError("invalid runner config: control_plane must be an object")
    base_url = raw.get("base_url")
    if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
        raise ProfileError("control_plane.base_url must be an http(s) URL")
    workspace_id = raw.get("workspace_id")
    if not isinstance(workspace_id, str) or not workspace_id:
        raise ProfileError("control_plane.workspace_id must be a non-empty string")
    try:
        uuid.UUID(workspace_id)
    except ValueError as exc:
        raise ProfileError("control_plane.workspace_id must be a uuid") from exc
    trust_root = raw.get("trust_root")
    host_id = raw.get("host_id")
    if not isinstance(trust_root, str) or not trust_root or not isinstance(host_id, str) or not host_id:
        raise ProfileError("control_plane.trust_root and control_plane.host_id must be non-empty strings")
    issuer_domain = raw.get("issuer_domain")
    if not isinstance(issuer_domain, str) or not issuer_domain:
        raise ProfileError("control_plane.issuer_domain must be a non-empty string")
    secret_ref = raw.get("secret_ref")
    if not isinstance(secret_ref, str) or not secret_ref:
        raise ProfileError("control_plane.secret_ref must be a secret reference (env:NAME or file:path)")
    resolve_secret_ref(secret_ref, profile_dir)  # fail fast at startup
    lease_ttl = raw.get("lease_ttl_seconds", 120.0)
    poll = raw.get("poll_interval_seconds", 5.0)
    upload_batch = raw.get("upload_batch", 100)
    data_domains_raw = raw.get("data_domains", [])
    if not isinstance(lease_ttl, (int, float)) or lease_ttl <= 0:
        raise ProfileError("control_plane.lease_ttl_seconds must be a positive number")
    if not isinstance(poll, (int, float)) or poll <= 0:
        raise ProfileError("control_plane.poll_interval_seconds must be a positive number")
    if not isinstance(upload_batch, int) or upload_batch <= 0:
        raise ProfileError("control_plane.upload_batch must be a positive integer")
    refresh_wait = raw.get("lease_refresh_wait_seconds", 5.0)
    if not isinstance(refresh_wait, (int, float)) or refresh_wait <= 0:
        raise ProfileError("control_plane.lease_refresh_wait_seconds must be a positive number")
    if not isinstance(data_domains_raw, list) or any(not isinstance(d, str) or not d for d in data_domains_raw):
        raise ProfileError("control_plane.data_domains must be an array of non-empty strings")
    if len(data_domains_raw) != len(set(data_domains_raw)):
        raise ProfileError("control_plane.data_domains must not contain duplicate domains")
    data_domains = tuple(data_domains_raw)
    lease_policy = _load_lease_policy(raw.get("lease_policy"))
    return ControlPlaneConfig(
        base_url=base_url.rstrip("/"),
        workspace_id=workspace_id,
        trust_root=trust_root,
        host_id=host_id,
        secret_ref=secret_ref,
        issuer_domain=issuer_domain,
        lease_ttl_seconds=float(lease_ttl),
        poll_interval_seconds=float(poll),
        upload_batch=upload_batch,
        lease_refresh_wait_seconds=float(refresh_wait),
        data_domains=data_domains,
        lease_policy=lease_policy,
    )


@dataclass(frozen=True)
class DurableConfig:
    """Durable profile settings (persistent task/action ledger storage)."""

    database_url: str
    workspace: str


@dataclass
class GovernanceLocalConfig:
    """Local policy profile (step7 5.1): fail-closed tool-level authorization
    configured by the business App, without any platform IAM.

    - ``rules`` — allow entries: ``{"tool": name, "domains": [...],
      "approval_required": bool}``. Anything not matching a rule is denied.
    - ``approvers`` — principals allowed to sign local approvals (5.4).
    - ``revoked_principals`` — locally revoked actors (5.3); revocation takes
      effect on the next dispatch.
    - ``write_enablement`` — protected-write gate (5.5): ``"disabled"``
      (default) refuses every non-readonly dispatch; ``"experimental"`` is
      the lower governance tier and requires a business-API attestation.
    """

    rules: tuple[dict, ...] = ()
    approvers: tuple[str, ...] = ()
    revoked_principals: tuple[str, ...] = ()
    write_enablement: str = "disabled"
    write_attestation: str | None = None
    budget_limit: float | None = None


def _load_governance(data: dict) -> GovernanceLocalConfig:
    """Parse and validate the optional ``governance`` block of ``runner.json``."""

    raw = data.get("governance")
    if raw is None:
        return GovernanceLocalConfig()
    if not isinstance(raw, dict):
        raise ProfileError("invalid runner config: governance must be an object")
    errors: list[str] = []
    rules_raw = raw.get("rules", [])
    if not isinstance(rules_raw, list) or not all(isinstance(r, dict) for r in rules_raw):
        errors.append("governance.rules must be an array of objects")
        rules_raw = []
    rules: list[dict] = []
    for i, rule in enumerate(rules_raw):
        tool = rule.get("tool")
        if not isinstance(tool, str) or not tool:
            errors.append(f"governance.rules[{i}].tool must be a non-empty string")
            continue
        domains = rule.get("domains", [])
        if not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
            errors.append(f"governance.rules[{i}].domains must be an array of strings")
            continue
        rules.append(
            {
                "tool": tool,
                "domains": tuple(domains),
                "approval_required": bool(rule.get("approval_required", False)),
            }
        )
    approvers_raw = raw.get("approvers", [])
    if not isinstance(approvers_raw, list) or not all(isinstance(a, str) and a for a in approvers_raw):
        errors.append("governance.approvers must be an array of non-empty strings")
        approvers_raw = []
    revoked_raw = raw.get("revoked_principals", [])
    if not isinstance(revoked_raw, list) or not all(isinstance(a, str) and a for a in revoked_raw):
        errors.append("governance.revoked_principals must be an array of non-empty strings")
        revoked_raw = []
    write_mode = raw.get("write_enablement", "disabled")
    if write_mode not in ("disabled", "experimental"):
        errors.append("governance.write_enablement must be 'disabled' or 'experimental'")
    attestation = raw.get("write_attestation")
    if write_mode == "experimental" and (not isinstance(attestation, str) or not attestation):
        errors.append(
            "governance.write_attestation is required for experimental write enablement: "
            "declare the business API's independent final-authorization enforcement"
        )
    budget_limit = raw.get("budget_limit")
    if budget_limit is not None and (
        isinstance(budget_limit, bool) or not isinstance(budget_limit, (int, float)) or budget_limit < 0
    ):
        errors.append("governance.budget_limit must be a non-negative number")
    if errors:
        raise ProfileError("invalid runner config: " + "; ".join(errors))
    return GovernanceLocalConfig(
        rules=tuple(rules),
        approvers=tuple(approvers_raw),
        revoked_principals=tuple(revoked_raw),
        write_enablement=str(write_mode),
        write_attestation=attestation if isinstance(attestation, str) else None,
        budget_limit=budget_limit,
    )


def _load_durable(data: dict) -> DurableConfig | None:
    """Parse and validate the optional ``durable`` block of ``runner.json``."""

    raw = data.get("durable")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProfileError("invalid runner config: durable must be an object")
    url = raw.get("database_url")
    if not isinstance(url, str) or not url:
        raise ProfileError("invalid runner config: durable.database_url must be a non-empty string")
    if not (url.startswith("sqlite:///") or url.startswith("postgresql+psycopg://")):
        raise ProfileError("durable.database_url must be sqlite:/// (development) or postgresql+psycopg:// (reference)")
    workspace = raw.get("workspace", "standalone")
    if not isinstance(workspace, str) or not workspace:
        raise ProfileError("durable.workspace must be a non-empty string")
    return DurableConfig(database_url=url, workspace=workspace)


class ProfileError(Exception):
    """Profile structure, integrity, or policy violation; startup fails."""


@dataclass(frozen=True)
class RunnerConfig:
    """Validated host configuration from ``runner.json``."""

    host: str
    port: int
    evidence_dir: Path
    model_backend: str  # "stub" | "endpoint"
    model_endpoint: str | None
    model_auth_env: str | None  # env var name holding endpoint auth material
    tool_allowlist: tuple[str, ...]
    shutdown_token_ref: str  # env var name or "file:<path>"
    max_request_bytes: int
    max_concurrency: int
    durable: DurableConfig | None = None
    control_plane: ControlPlaneConfig | None = None
    evidence: EvidenceConfig | None = None
    # Optional per-tool JSON Schemas for dispatch RESULT validation
    # (runner.json ``tool_output_schemas``). Deliberately NOT part of the
    # execution-definition digest: it gates result consumption, not admission,
    # so persisted frozen definitions stay valid across upgrades.
    tool_output_schemas: dict[str, dict | bool] = field(default_factory=dict)
    # Explicit agent-controller-loop opt-in (runner.json ``controller_loop``):
    # execution drives the shared graph-free controller whose continuation is
    # the durable accepted-decision chain, instead of the fixed preview graph.
    # Requires the durable profile; off by default.
    controller_loop: bool = False
    # The autonomous harness implementation when ``controller_loop`` is on
    # (runner.json ``harness``): the shared graph-free controller (default)
    # or the Deep Agents SDK adapter (M2-T1d). Ordinary execution requests
    # cannot select it — only the trusted profile does.
    harness: str = "controller"
    # Host-side Deep Agents assembly options; present only when runner.json
    # declares the optional ``deepagents`` block.
    deepagents: DeepAgentsHostConfig | None = None


@dataclass(frozen=True)
class TrustedIdentity:
    """Server-side identity resolved from trust material."""

    principal: str
    role: str
    domains: tuple[str, ...]
    credential_sha256: str


def resolve_secret_ref(ref: str, profile_dir: Path) -> str:
    """Resolve a secret reference (``env:NAME`` or ``file:relative/path``)."""

    if ref.startswith("env:"):
        name = ref[4:]
        value = os.environ.get(name)
        if not value:
            raise ProfileError(f"secret reference env:{name} is not set")
        return value
    if ref.startswith("file:"):
        path = profile_dir / ref[5:]
        if not path.is_file():
            raise ProfileError(f"secret reference file:{ref[5:]} does not exist")
        value = path.read_text(encoding="utf-8").strip()
        if not value:
            raise ProfileError(f"secret reference file:{ref[5:]} is empty")
        return value
    raise ProfileError(f"secret reference must start with 'env:' or 'file:': {ref!r}")


def _load_json_content(content: bytes, label: str) -> dict:
    """Parse one JSON document from already-verified bytes."""

    try:
        data = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ProfileError(f"unreadable {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{label} must be a JSON object")
    return data


def _load_json(path: Path, label: str) -> dict:
    if not path.is_file():
        raise ProfileError(f"missing profile file: {label} ({path.name})")
    return _load_json_content(path.read_bytes(), label)


def _check_local_schema_refs(value: object) -> None:
    if isinstance(value, dict):
        for keyword in ("$ref", "$dynamicRef"):
            ref = value.get(keyword)
            if ref is not None and (not isinstance(ref, str) or not ref.startswith("#")):
                raise ProfileError("preview tool schemas support internal references only")
        for item in value.values():
            _check_local_schema_refs(item)
    elif isinstance(value, list):
        for item in value:
            _check_local_schema_refs(item)


@dataclass(frozen=True)
class _LoadedManifest:
    """Manifest plus the exact verified bytes every listed file resolved to."""

    manifest: ArtifactManifest
    raw: dict
    verified: dict[str, bytes]


def _load_manifest(profile_dir: Path, artifact_dir: Path) -> _LoadedManifest:
    """Load the artifact manifest and verify its listed files.

    ``artifact_dir`` is where the manifest, signature envelope and ``files/``
    content live; host configuration is never read from it.
    """

    try:
        raw = read_artifact_json(artifact_dir / "agent-manifest.json", "agent manifest")
        manifest = validate_manifest_dict(raw)
    except (ManifestError, ArtifactAdmissionError) as exc:
        raise ProfileError(f"invalid agent manifest: {exc}") from exc

    verified: dict[str, bytes] = {}
    for entry in manifest.files:
        content_path = artifact_dir / "files" / entry.path
        if not content_path.resolve().is_relative_to((artifact_dir / "files").resolve()):
            raise ProfileError(f"manifest file escapes files directory: {entry.path!r}")
        if content_path.is_file():
            # One read per file: the bytes that pass the digest check are the
            # bytes the rest of startup consumes, so a swap after admission
            # cannot change what the runner executes.
            try:
                content = content_path.read_bytes()
            except OSError as exc:
                raise ProfileError(f"cannot read manifest file: {entry.path!r}") from exc
            if sha256_hex(content) != entry.sha256:
                raise ProfileError(f"manifest digest mismatch for {entry.path!r}")
            if len(content) != entry.size:
                raise ProfileError(f"manifest size mismatch for {entry.path!r}")
            verified[entry.path] = content
        else:
            raise ProfileError(f"manifest file missing from profile: files/{entry.path}")
    return _LoadedManifest(manifest=manifest, raw=raw, verified=verified)


def verify_profile_artifact(
    profile_dir: Path,
    policy: ArtifactTrustPolicy,
    *,
    artifact_dir: Path | None = None,
) -> VerifiedArtifact:
    """Preflight the same file integrity and publisher checks used at startup.

    This only reads artifact files; host credentials, execution resources and
    model or tool adapters are not needed for an artifact-only preflight.
    """

    profile_dir = profile_dir.resolve()
    artifact = (artifact_dir or profile_dir).resolve()
    loaded = _load_manifest(profile_dir, artifact)
    try:
        return verify_artifact_admission(loaded.raw, profile_dir, policy, artifact_dir=artifact)
    except ArtifactAdmissionError as exc:
        raise ProfileError(f"artifact admission refused: {exc}") from exc


def _load_config(profile_dir: Path) -> RunnerConfig:
    config_path = profile_dir / "runner.json"
    if not config_path.is_file():
        raise ProfileError("missing profile file: runner config (runner.json)")
    config_content = config_path.read_bytes()
    data = _load_json_content(config_content, "runner config")
    errors: list[str] = []

    host = data.get("host", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost"):
        errors.append("host must be a loopback address in the preview profile")
    port = data.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port < 65536):
        errors.append("port must be an integer in [0, 65536) (0 = OS-assigned)")

    evidence_dir = data.get("evidence_dir")
    if not isinstance(evidence_dir, str) or not evidence_dir:
        errors.append("evidence_dir must be a non-empty string")

    model = data.get("model", {})
    if not isinstance(model, dict):
        errors.append("model must be an object")
        model = {}
    model_backend = model.get("backend", "stub")
    if not isinstance(model_backend, str) or model_backend not in {"stub", "endpoint"}:
        errors.append("model.backend must be 'stub' or 'endpoint'")
    model_endpoint = model.get("endpoint")
    model_auth_env = model.get("auth_env")
    if model_backend == "endpoint" and (not isinstance(model_endpoint, str) or not model_endpoint):
        errors.append("model.endpoint is required when backend is 'endpoint'")
    elif model_backend == "endpoint":
        try:
            endpoint_url = urlsplit(model_endpoint if isinstance(model_endpoint, str) else "")
            if endpoint_url.scheme not in ("http", "https") or not endpoint_url.hostname:
                errors.append("model.endpoint must be an HTTP(S) URL")
        except ValueError:
            errors.append("model.endpoint must be an HTTP(S) URL")

    # step7 4.3: reject plaintext secrets at load time — a secret-shaped
    # field must carry a reference (env:/file:/ref:), never an inline value.
    from hecate_governance.secrets import find_plaintext_secrets

    for leak in find_plaintext_secrets(data):
        errors.append(f"plaintext secret in configuration: {leak} (use env:/file: references)")

    allowlist = data.get("tool_allowlist", [])
    output_schemas = data.get("tool_output_schemas", {})
    controller_loop = data.get("controller_loop", False)
    if not isinstance(controller_loop, bool):
        errors.append("controller_loop must be a boolean")
    harness = data.get("harness", "controller")
    if harness not in ("controller", "deepagents"):
        errors.append("harness must be 'controller' or 'deepagents'")
    elif harness == "deepagents" and not controller_loop:
        errors.append("harness 'deepagents' requires controller_loop")
    if not isinstance(output_schemas, dict) or not all(
        isinstance(schema, dict) or (name == MANAGED_SKILL_TOOL and isinstance(schema, bool))
        for name, schema in output_schemas.items()
    ):
        errors.append("tool_output_schemas must be an object of JSON Schemas")
    else:
        try:
            schema = load_managed_skill_output_schema(config_content)
            if schema is not None:
                _check_local_schema_refs(schema)
                Draft202012Validator.check_schema(schema)
                output_schemas[MANAGED_SKILL_TOOL] = schema
        except (InvalidOperation, ProfileError, SchemaError, RecursionError, ValueError, TypeError, KeyError):
            errors.append("managed Skill output must use a valid JSON Schema with local references")
    if not isinstance(allowlist, list) or any(not isinstance(name, str) or not name for name in allowlist):
        errors.append("tool_allowlist must be an array of non-empty strings")
    elif len(allowlist) != len(set(allowlist)):
        errors.append("tool_allowlist must not contain duplicate tools")

    shutdown_ref = data.get("shutdown_token_ref")
    if not isinstance(shutdown_ref, str) or not shutdown_ref:
        errors.append("shutdown_token_ref must be a non-empty secret reference")

    max_request_bytes = data.get("max_request_bytes", 1 << 20)
    if not isinstance(max_request_bytes, int) or isinstance(max_request_bytes, bool) or max_request_bytes <= 0:
        errors.append("max_request_bytes must be a positive integer")

    max_concurrency = data.get("max_concurrency", 1)
    if not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool) or max_concurrency != 1:
        errors.append("max_concurrency must be 1 in the preview profile")

    if errors:
        raise ProfileError("invalid runner config: " + "; ".join(errors))

    # Validation above guarantees a non-empty string; narrow without assert
    # (ruff S101) for the type checker.
    evidence_dir_str = evidence_dir if isinstance(evidence_dir, str) else ""

    durable_config = _load_durable(data)
    evidence_config = _load_evidence(data, profile_dir)
    if evidence_config is not None and evidence_config.backend == "durable" and durable_config is None:
        raise ProfileError("evidence.backend 'durable' requires the durable profile (durable.database_url)")
    if controller_loop and durable_config is None:
        raise ProfileError("controller_loop requires the durable profile (durable.database_url)")

    deepagents_config = None
    if harness == "deepagents":
        from .deepagents import load_deepagents_config

        try:
            deepagents_config = load_deepagents_config(data, profile_dir)
        except ValueError as exc:
            raise ProfileError(f"invalid runner config: {exc}") from exc

    return RunnerConfig(
        durable=durable_config,
        control_plane=_load_control_plane(data, profile_dir),
        evidence=evidence_config,
        host=host if isinstance(host, str) else "127.0.0.1",
        port=port,
        evidence_dir=profile_dir / evidence_dir_str,
        model_backend=model_backend,
        model_endpoint=model_endpoint if model_backend == "endpoint" else None,
        model_auth_env=model_auth_env if isinstance(model_auth_env, str) else None,
        tool_allowlist=tuple(allowlist),
        tool_output_schemas=output_schemas,
        controller_loop=controller_loop,
        harness=harness if isinstance(harness, str) else "controller",
        deepagents=deepagents_config,
        shutdown_token_ref=shutdown_ref,
        max_request_bytes=max_request_bytes,
        max_concurrency=1,
    )


@dataclass(frozen=True)
class EvidenceConfig:
    """Evidence retention settings (optional top-level ``evidence`` block).

    ``retention_days``/``capacity_limit`` are ``None`` when not configured —
    the no-policy default is explicit (no limits, no expiry) and reported
    as such by the capability summary. Units are declared by the backend
    (jsonl: bytes; durable: rows).
    """

    dir_override: Path | None
    backend: str  # "jsonl" | "durable"
    retention_days: int | None
    capacity_limit: int | None


def _load_evidence(data: dict, profile_dir: Path) -> EvidenceConfig | None:
    """Parse and validate the optional ``evidence`` block of ``runner.json``."""

    raw = data.get("evidence")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProfileError("invalid runner config: evidence must be an object")
    backend = raw.get("backend", "jsonl")
    if backend not in ("jsonl", "durable"):
        raise ProfileError("evidence.backend must be 'jsonl' or 'durable'")
    dir_raw = raw.get("dir")
    if dir_raw is not None and (not isinstance(dir_raw, str) or not dir_raw):
        raise ProfileError("evidence.dir must be a non-empty string")
    retention_days = raw.get("retention_days")
    if retention_days is not None and (
        not isinstance(retention_days, int) or isinstance(retention_days, bool) or retention_days < 1
    ):
        raise ProfileError("evidence.retention_days must be a positive integer")
    capacity_limit = raw.get("capacity_limit")
    if capacity_limit is not None and (
        not isinstance(capacity_limit, int) or isinstance(capacity_limit, bool) or capacity_limit < 1
    ):
        raise ProfileError("evidence.capacity_limit must be a positive integer")
    return EvidenceConfig(
        dir_override=(profile_dir / dir_raw) if isinstance(dir_raw, str) else None,
        backend=backend,
        retention_days=retention_days,
        capacity_limit=capacity_limit,
    )


def _load_identities(profile_dir: Path) -> tuple[TrustedIdentity, ...]:
    data = _load_json(profile_dir / "identity.json", "identity trust material")
    entries = data.get("identities")
    if not isinstance(entries, list) or not entries:
        raise ProfileError("identity.json must carry a non-empty 'identities' array")

    identities: list[TrustedIdentity] = []
    seen_credentials: set[str] = set()
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            raise ProfileError(f"identities[{index}] must be an object")
        errors: list[str] = []
        principal = item.get("principal")
        if not isinstance(principal, str) or not principal:
            errors.append("principal must be a non-empty string")
        role = item.get("role")
        if role != PREVIEW_ROLE:
            errors.append(f"role must be {PREVIEW_ROLE!r} in the preview profile")
        domains = item.get("domains")
        if not isinstance(domains, list) or not domains or any(not isinstance(d, str) or not d for d in domains):
            errors.append("domains must be a non-empty array of strings")
        credential = item.get("credential")
        if not isinstance(credential, str) or not credential:
            errors.append("credential must be a non-empty secret reference")
        if errors:
            raise ProfileError(f"invalid identities[{index}]: " + "; ".join(errors))

        material = resolve_secret_ref(credential, profile_dir)
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
        if digest in seen_credentials:
            raise ProfileError(f"identities[{index}]: duplicate credential material")
        seen_credentials.add(digest)
        identities.append(
            TrustedIdentity(
                principal=principal,
                role=role,
                domains=tuple(domains),
                credential_sha256=digest,
            )
        )
    return tuple(identities)


def resolve_identity(identities: tuple[TrustedIdentity, ...], presented: str) -> TrustedIdentity | None:
    """Constant-time lookup of a presented credential against trust material."""

    digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
    for identity in identities:
        if hmac.compare_digest(identity.credential_sha256, digest):
            return identity
    return None


@dataclass(frozen=True)
class Profile:
    """A fully validated startup profile."""

    directory: Path
    manifest: ArtifactManifest
    config: RunnerConfig
    identities: tuple[TrustedIdentity, ...]
    shutdown_token: str
    entry_content: bytes
    tool_schemas: dict[str, dict]
    tool_output_schemas: dict[str, dict | bool] = field(default_factory=dict)
    governance: GovernanceLocalConfig = field(default_factory=GovernanceLocalConfig)
    # Set only under strict artifact admission (--artifact-trust): the
    # verified publisher/key facts of the signed manifest. Absent means
    # admission was not enabled — never that a digest pass authenticated a
    # publisher.
    artifact_admission: VerifiedArtifact | None = None
    # Where the artifact content (manifest, signature, files/) lives. Equals
    # `directory` in the single-directory layout; in release layout it names
    # the installed release the activation pointer selected. Host-owned state
    # (runner.json, identity.json, secrets, evidence) always resolves from
    # `directory`, never from here.
    artifact_directory: Path = field(default_factory=Path)
    managed_skill: ManagedSkillBinding | None = None

    def execution_definition_digest(self, dispatch_binding: str | None = None) -> str:
        """Fingerprint the execution entry, artifact and business dispatch binding."""
        from hecate_durable.contracts.durable import canonical_request_digest

        graph_contract = "runner-linear-v1"
        if self.config.controller_loop:
            graph_contract = "runner-deepagents/1" if self.config.harness == "deepagents" else "agent-loop/1"
        return canonical_request_digest(
            {
                "graph_contract": graph_contract,
                "manifest": self.manifest.to_dict(),
                "tool_allowlist": list(self.config.tool_allowlist),
                "tool_schemas": self.tool_schemas,
                "model_backend": self.config.model_backend,
                "model_endpoint": self.config.model_endpoint,
                "model_auth_env": self.config.model_auth_env,
                "dispatch_binding": dispatch_binding,
            }
        )

    def config_fingerprint(self, dispatch_binding: str | None = None) -> str:
        """The host's local configuration fingerprint (step7 I-Cb).

        SHA-256 over canonical JSON of the runner profile (secret references
        by name only — never resolved values) plus the execution definition
        digest. Reported at the credential exchange and every pull so the
        platform can compare it against the operator's armed expectation;
        the value is computed locally and never accepted from request data.
        """

        from hecate_durable.contracts.durable import canonical_request_digest

        return canonical_request_digest(
            {
                "config": _load_json(self.directory / "runner.json", "runner config"),
                "identity": _load_json(self.directory / "identity.json", "identity trust material"),
                "execution_definition": self.execution_definition_digest(dispatch_binding),
            }
        )

    def capabilities_summary(self) -> dict:
        summary = {
            "backend_type": self.manifest.backend_type,
            "backend_compat_version": self.manifest.backend_compat_version,
            "model_source": self.config.model_backend,
            "harness": self.config.harness if self.config.controller_loop else "fixed-plan",
            "read_tools": sorted(self.config.tool_allowlist),
        }
        if self.config.durable is not None:
            summary["durable"] = True
            summary["durable_workspace"] = self.config.durable.workspace
        evidence = self.config.evidence
        summary["evidence_backend"] = evidence.backend if evidence is not None else "jsonl"
        summary["evidence_retention_days"] = evidence.retention_days if evidence is not None else None
        summary["evidence_capacity_limit"] = evidence.capacity_limit if evidence is not None else None
        # The no-policy default is declared, not silent: no limits, no expiry.
        summary["evidence_policy_configured"] = evidence is not None
        return summary


def load_profile(
    profile_dir: Path,
    *,
    artifact_dir: Path | None = None,
    artifact_trust: ArtifactTrustPolicy | None = None,
) -> Profile:
    """Load and validate a profile; raise :class:`ProfileError` on any violation.

    ``profile_dir`` is always the HOST configuration directory: runner.json,
    identity.json, secret references and evidence resolve against it, and
    ``Profile.directory`` keeps that meaning. ``artifact_dir`` names where the
    manifest, signature envelope and listed files
    live; it defaults to ``profile_dir`` for the single-directory layout.

    The preview gate runs after structural validation: a manifest declaring
    ``write`` or ``approval_required`` tools fails startup naming the tool,
    and the tool allowlist must be a subset of the manifest's ``read`` tools.

    With ``artifact_trust`` supplied, strict publisher admission runs after
    the digest checks: an unsigned artifact, an untrusted or revoked
    publisher/key, an unsupported signature version/algorithm or a broken
    signature refuses startup — there is no fallback to digest-only mode.
    """

    profile_dir = profile_dir.resolve()
    if not profile_dir.is_dir():
        raise ProfileError(f"profile directory does not exist: {profile_dir}")
    artifact = (artifact_dir or profile_dir).resolve()
    if not artifact.is_dir():
        raise ProfileError(f"artifact directory does not exist: {artifact}")

    loaded = _load_manifest(profile_dir, artifact)
    manifest = loaded.manifest
    compat_error = manifest_backend_compat_error(manifest)
    if compat_error is not None:
        raise ProfileError(compat_error)
    if manifest.contract_version != "0.1":
        raise ProfileError("preview supports only contract_version='0.1'")
    supported = {"submit", "read_events_cursor", "cancel", "local_evidence"}
    if set(manifest.required_capabilities) - supported:
        raise ProfileError("manifest requires unsupported capabilities")

    artifact_admission: VerifiedArtifact | None = None
    if artifact_trust is not None:
        try:
            artifact_admission = verify_artifact_admission(
                loaded.raw, profile_dir, artifact_trust, artifact_dir=artifact
            )
        except ArtifactAdmissionError as exc:
            raise ProfileError(f"artifact admission refused: {exc}") from exc

    config = _load_config(profile_dir)
    if manifest.backend_type == CONTROLLER_BACKEND_TYPE and (
        config.durable is None or not config.controller_loop or config.harness != "controller"
    ):
        # The controller identity promises decision-chain execution; refuse
        # to serve it on a binding that would fall back to the legacy
        # preview entry or reinterpret it under another harness. Round the
        # graph-free preview entry lands, this requirement narrows to the
        # entry selection itself.
        raise ProfileError(
            "the controller entry requires the durable profile with the controller loop "
            "binding (config.durable + config.controller_loop + harness='controller')"
        )
    if manifest.backend_type == DEEPAGENTS_BACKEND_TYPE and (
        config.durable is None or not config.controller_loop or config.harness != "deepagents"
    ):
        # The deep-agents identity promises Deep Agents execution: serving
        # it under any other binding would break the frozen semantics the
        # signature vouches for.
        raise ProfileError(
            "the deep-agents entry requires the durable profile with the Deep Agents harness "
            "binding (config.durable + config.controller_loop + harness='deepagents')"
        )
    if (
        artifact_admission is not None
        and config.harness == "deepagents"
        and manifest.backend_type != DEEPAGENTS_BACKEND_TYPE
    ):
        raise ProfileError("the Deep Agents harness requires a signed agent-deep-agents artifact")
    identities = _load_identities(profile_dir)

    allowed_permissions = _DURABLE_ALLOWED_PERMISSIONS if config.durable is not None else {"read"}
    for tool in manifest.tools:
        if tool.permission not in allowed_permissions:
            qualifier = (
                "only 'read' tools are allowed"
                if config.durable is None
                else (
                    "only 'read', durable-profile 'write', and 'approval_required' (persistent wait) tools are allowed"
                )
            )
            raise ProfileError(f"profile forbids tool {tool.name!r} with permission {tool.permission!r}; {qualifier}")

    manifest_admitted = {tool.name for tool in manifest.tools if tool.permission in allowed_permissions}
    # The preview host provides fixed builtin tools; a manifest that declares
    # the same name must carry an admitted permission. Anything else in the
    # allowlist must be an explicitly declared tool.
    builtin_admitted = set(BUILTIN_TOOL_SCHEMAS)
    unknown = [name for name in config.tool_allowlist if name not in builtin_admitted and name not in manifest_admitted]
    if unknown:
        raise ProfileError(
            f"tool_allowlist entries not declared with an admitted permission in the manifest: {unknown}"
        )
    skill_enabled = MANAGED_SKILL_TOOL in config.tool_allowlist
    unmapped = set(config.tool_allowlist) - set(BUILTIN_TOOL_SCHEMAS) - {MANAGED_SKILL_TOOL}
    if unmapped:
        raise ProfileError(f"preview has no tool adapter for: {sorted(unmapped)}")

    schemas = {name: BUILTIN_TOOL_SCHEMAS[name] for name in config.tool_allowlist if name in BUILTIN_TOOL_SCHEMAS}
    managed_skill = None
    if skill_enabled and (
        artifact_admission is None
        or config.control_plane is None
        or config.durable is None
        or config.harness != "deepagents"
        or config.deepagents is None
        or not config.deepagents.isolated_worker_image
    ):
        raise ProfileError(
            "managed Skill execution requires a signed artifact and an isolated managed Deep Agents profile"
        )
    verified_files = {entry.path for entry in manifest.files}
    for tool in manifest.tools:
        if tool.name not in config.tool_allowlist:
            continue
        if tool.schema_ref not in verified_files:
            raise ProfileError(f"tool schema must be a digest-verified manifest file: {tool.schema_ref!r}")
        # Consume the digest-verified bytes, not a fresh disk read: what was
        # admitted is what the engine registers, even if the file changes now.
        schema = _load_json_content(loaded.verified[tool.schema_ref], f"tool schema {tool.name}")
        if tool.name == MANAGED_SKILL_TOOL:
            if tool.permission != "approval_required":
                raise ProfileError("managed Skill scripts require the approved-action permission")
            try:
                managed_skill = ManagedSkillBinding.from_dict(schema.pop("x-hecate-managed-skill", None))
            except ValueError as exc:
                raise ProfileError(f"invalid managed Skill binding: {exc}") from exc
            if schema != MANAGED_SKILL_INPUT_SCHEMA:
                raise ProfileError("managed Skill scripts accept only the bounded domain and argv schema")
        _check_local_schema_refs(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ProfileError(f"invalid tool schema for {tool.name}") from exc
        schemas[tool.name] = schema

    entry_content = loaded.verified[manifest.entry]
    entry = _load_json_content(entry_content, "preview entry")
    if entry.get("kind") != "entry" or entry.get("tools") != list(config.tool_allowlist):
        raise ProfileError("preview entry must declare kind='entry' and the configured tools in order")

    shutdown_token = resolve_secret_ref(config.shutdown_token_ref, profile_dir)
    if config.model_auth_env and not os.environ.get(config.model_auth_env):
        raise ProfileError(f"model auth reference env:{config.model_auth_env} is not set")

    return Profile(
        directory=profile_dir,
        manifest=manifest,
        config=config,
        identities=identities,
        shutdown_token=shutdown_token,
        entry_content=entry_content,
        tool_schemas=schemas,
        tool_output_schemas=getattr(config, "tool_output_schemas", {}),
        governance=_load_governance(_raw_config_for_governance(profile_dir)),
        artifact_admission=artifact_admission,
        artifact_directory=artifact,
        managed_skill=managed_skill,
    )


def _raw_config_for_governance(profile_dir: Path) -> dict:
    """Re-read the raw runner.json for the governance block (kept additive)."""
    config_path = profile_dir / "runner.json"
    try:
        parsed = _load_json(config_path, "runner config")
    except ProfileError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
