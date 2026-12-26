"""Profile loading and preview-gate tests (hecate-runner-preview tasks 2.2/2.3).

Covers the fail-fast paths the standalone-runner-host spec requires:
missing artifacts, digest mismatch, unresolvable secret references,
write-tool rejection, allowlist violations, and read_only-only roles.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hecate_runner.profile import ProfileError, load_profile, resolve_identity
from hecate_runtime.manifest import sha256_hex

ENTRY_NAME = "agents/summary/main.json"
ENTRY_CONTENT = b'{"kind": "entry", "tools": ["query_inventory"]}'


def _write_profile(
    tmp_path: Path,
    *,
    tools: list[dict] | None = None,
    allowlist: list[str] | None = None,
    backend_type: str = "pregel",
    backend_compat_version: str = "0.1",
    config_extra: dict | None = None,
) -> Path:
    profile = tmp_path / "profile"
    (profile / "files" / "agents/summary").mkdir(parents=True, exist_ok=True)
    (profile / "files" / ENTRY_NAME).write_bytes(ENTRY_CONTENT)

    manifest = {
        "manifest_version": "1",
        "contract_version": "0.1",
        "backend_type": backend_type,
        "backend_compat_version": backend_compat_version,
        "entry": ENTRY_NAME,
        "files": [{"path": ENTRY_NAME, "sha256": sha256_hex(ENTRY_CONTENT), "size": len(ENTRY_CONTENT)}],
    }
    if tools is not None:
        manifest["tools"] = tools
    (profile / "agent-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    config = {
        "host": "127.0.0.1",
        "port": 0,
        "evidence_dir": "evidence",
        "model": {"backend": "stub"},
        "tool_allowlist": allowlist if allowlist is not None else ["query_inventory"],
        "shutdown_token_ref": "env:RUNNER_SHUTDOWN_TOKEN",
    }
    if config_extra is not None:
        config.update(config_extra)
    (profile / "runner.json").write_text(json.dumps(config), encoding="utf-8")

    (profile / "identity.json").write_text(
        json.dumps(
            {
                "identities": [
                    {
                        "principal": "app-reader",
                        "role": "read_only",
                        "domains": ["domain_a"],
                        "credential": "file:secrets/app-reader-token",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (profile / "secrets").mkdir(exist_ok=True)
    (profile / "secrets/app-reader-token").write_text("reader-secret-token", encoding="utf-8")
    return profile


@pytest.fixture()
def _shutdown_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_SHUTDOWN_TOKEN", "shutdown-token-value")


def test_valid_profile_loads(tmp_path: Path, _shutdown_env: None) -> None:
    profile = load_profile(_write_profile(tmp_path))
    assert profile.manifest.entry == ENTRY_NAME
    assert profile.config.tool_allowlist == ("query_inventory",)
    assert profile.identities[0].principal == "app-reader"
    assert profile.entry_content == ENTRY_CONTENT


def test_missing_manifest_fails_fast(tmp_path: Path, _shutdown_env: None) -> None:
    profile_dir = _write_profile(tmp_path)
    (profile_dir / "agent-manifest.json").unlink()
    with pytest.raises(ProfileError, match="agent manifest"):
        load_profile(profile_dir)


def test_digest_mismatch_fails_startup(tmp_path: Path, _shutdown_env: None) -> None:
    profile_dir = _write_profile(tmp_path)
    (profile_dir / "files" / ENTRY_NAME).write_bytes(b"tampered")
    with pytest.raises(ProfileError, match="digest mismatch"):
        load_profile(profile_dir)


def test_missing_trust_material_fails_startup(tmp_path: Path, _shutdown_env: None) -> None:
    profile_dir = _write_profile(tmp_path)
    (profile_dir / "identity.json").unlink()
    with pytest.raises(ProfileError, match="identity trust material"):
        load_profile(profile_dir)


def test_unresolved_secret_reference_fails_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile_dir = _write_profile(tmp_path)
    monkeypatch.delenv("RUNNER_SHUTDOWN_TOKEN", raising=False)
    with pytest.raises(ProfileError, match="RUNNER_SHUTDOWN_TOKEN"):
        load_profile(profile_dir)


def test_write_tool_in_manifest_fails_startup_naming_tool(tmp_path: Path, _shutdown_env: None) -> None:
    profile_dir = _write_profile(
        tmp_path,
        tools=[{"name": "update_record", "schema_ref": "schemas/update.json", "permission": "write"}],
    )
    with pytest.raises(ProfileError, match="update_record.*write"):
        load_profile(profile_dir)


def test_approval_tool_in_manifest_fails_startup(tmp_path: Path, _shutdown_env: None) -> None:
    profile_dir = _write_profile(
        tmp_path,
        tools=[{"name": "submit_ticket", "schema_ref": "schemas/ticket.json", "permission": "approval_required"}],
    )
    with pytest.raises(ProfileError, match="submit_ticket"):
        load_profile(profile_dir)


def test_allowlist_beyond_manifest_read_tools_fails(tmp_path: Path, _shutdown_env: None) -> None:
    profile_dir = _write_profile(
        tmp_path,
        tools=[{"name": "query_inventory", "schema_ref": "schemas/q.json", "permission": "read"}],
        allowlist=["query_inventory", "read_docs"],
    )
    with pytest.raises(ProfileError, match="read_docs"):
        load_profile(profile_dir)


def test_non_read_only_role_rejected(tmp_path: Path) -> None:
    profile_dir = _write_profile(tmp_path)
    data = json.loads((profile_dir / "identity.json").read_text(encoding="utf-8"))
    data["identities"][0]["role"] = "admin"
    (profile_dir / "identity.json").write_text(json.dumps(data), encoding="utf-8")
    import os

    os.environ.setdefault("RUNNER_SHUTDOWN_TOKEN", "shutdown-token-value")
    try:
        with pytest.raises(ProfileError, match="read_only"):
            load_profile(profile_dir)
    finally:
        os.environ.pop("RUNNER_SHUTDOWN_TOKEN", None)


def test_resolve_identity_constant_time_lookup(tmp_path: Path, _shutdown_env: None) -> None:
    profile = load_profile(_write_profile(tmp_path))
    assert resolve_identity(profile.identities, "reader-secret-token") is not None
    assert resolve_identity(profile.identities, "wrong-token") is None
    assert resolve_identity(profile.identities, "") is None


@pytest.mark.parametrize(
    "field, value",
    [
        ("backend_type", "foreign-runtime"),
        ("backend_compat_version", "99"),
        ("contract_version", "99"),
        ("required_capabilities", ["long_task_recovery"]),
    ],
)
def test_unsupported_manifest_fails_at_startup(tmp_path, _shutdown_env, field, value):
    profile_dir = _write_profile(tmp_path)
    path = profile_dir / "agent-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest[field] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(profile_dir)


class TestControllerEntryIdentity:
    """M1-T2: the graph-free controller entry is the versioned identity."""

    def test_controller_identity_admits_with_durable_loop_binding(self, tmp_path, _shutdown_env):
        profile = load_profile(
            _write_profile(
                tmp_path,
                backend_type="agent-controller",
                backend_compat_version="1",
                config_extra={
                    "controller_loop": True,
                    "durable": {"database_url": f"sqlite:///{tmp_path / 'controller.db'}", "workspace": "ws-a"},
                },
            )
        )
        assert profile.manifest.backend_type == "agent-controller"
        assert profile.manifest.backend_compat_version == "1"

    def test_controller_identity_requires_the_loop_binding(self, tmp_path, _shutdown_env):
        with pytest.raises(ProfileError, match="controller loop binding"):
            load_profile(_write_profile(tmp_path, backend_type="agent-controller", backend_compat_version="1"))

    def test_controller_identity_rejects_foreign_compat_version(self, tmp_path, _shutdown_env):
        with pytest.raises(ProfileError, match="graph_artifact_retired"):
            load_profile(_write_profile(tmp_path, backend_type="agent-controller", backend_compat_version="99"))

    def test_legacy_graph_artifacts_retire_with_a_stable_reason(self, tmp_path, _shutdown_env):
        for backend_type, compat_version in (("pregel", "99"), ("foreign-runtime", "0.1")):
            with pytest.raises(ProfileError, match="graph_artifact_retired"):
                load_profile(_write_profile(tmp_path, backend_type=backend_type, backend_compat_version=compat_version))


@pytest.mark.parametrize(
    "field, value",
    [("host", "0.0.0.0"), ("max_concurrency", True), ("tool_allowlist", ["query_inventory", "query_inventory"])],  # noqa: S104
)
def test_invalid_preview_configuration_fails_at_startup(tmp_path, _shutdown_env, field, value):
    profile_dir = _write_profile(tmp_path)
    path = profile_dir / "runner.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config[field] = value
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(profile_dir)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "other"},
        {"$ref": "https://example.invalid/schema"},
        {"allOf": [{"$dynamicRef": "https://example.invalid/schema#anchor"}]},
    ],
)
def test_invalid_managed_skill_output_schema_refused_at_startup(tmp_path, _shutdown_env, schema):
    profile_dir = _write_profile(tmp_path, config_extra={"tool_output_schemas": {"execute_skill_script": schema}})
    with pytest.raises(ProfileError, match="valid JSON Schema with local references"):
        load_profile(profile_dir)


def test_empty_secret_fails_at_startup(tmp_path, _shutdown_env):
    profile_dir = _write_profile(tmp_path)
    (profile_dir / "secrets/app-reader-token").write_text("  ", encoding="utf-8")
    with pytest.raises(ProfileError, match="empty"):
        load_profile(profile_dir)


def test_declared_tool_requires_verified_schema(tmp_path, _shutdown_env):
    profile_dir = _write_profile(
        tmp_path,
        tools=[
            {
                "name": "query_inventory",
                "permission": "read",
                "schema_ref": "schemas/inventory.json",
            }
        ],
    )
    with pytest.raises(ProfileError, match="digest-verified"):
        load_profile(profile_dir)


def test_external_schema_refs_fail_startup_without_network(tmp_path, _shutdown_env):
    schema_name = "schemas/inventory.json"
    profile_dir = _write_profile(
        tmp_path,
        tools=[
            {
                "name": "query_inventory",
                "permission": "read",
                "schema_ref": schema_name,
            }
        ],
    )
    schema_content = b'{"$ref": "https://unexpected.example/schema"}'
    schema_path = profile_dir / "files" / schema_name
    schema_path.parent.mkdir()
    schema_path.write_bytes(schema_content)
    manifest_path = profile_dir / "agent-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append({"path": schema_name, "sha256": sha256_hex(schema_content), "size": len(schema_content)})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ProfileError, match="internal references only"):
        load_profile(profile_dir)


def test_plaintext_secret_in_runner_config_rejected(tmp_path, monkeypatch):
    """step7 4.3 — an inline secret-shaped field in runner.json fails startup
    with an explicit ProfileError; no degraded start, no silent acceptance."""
    import json

    from conftest_runner import write_profile

    monkeypatch.setenv("RUNNER_SHUTDOWN_TOKEN", "shutdown")
    profile_dir = write_profile(tmp_path, with_write_tool=True)
    config_path = profile_dir / "runner.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["model"] = {"backend": "stub", "api_key": "sk-inline-plaintext"}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ProfileError, match="plaintext secret"):
        load_profile(profile_dir)


@pytest.mark.parametrize(
    ("schema", "valid"),
    [
        ('{"type":"number","maximum":1.0000000000000001}', True),
        ('{"maximum":1,"maximum":2}', False),
        (r'{"properties":{"x":{"type":"number","\u0074ype":"integer"}}}', False),
    ],
)
def test_managed_output_schema_preserves_exact_tokens(tmp_path, _shutdown_env, schema, valid):
    from hecate_runner.skill_dispatch import managed_skill_output_matches

    profile_dir = _write_profile(
        tmp_path, config_extra={"tool_output_schemas": {"execute_skill_script": "MANAGED_SCHEMA"}}
    )
    path = profile_dir / "runner.json"
    path.write_text(path.read_text(encoding="utf-8").replace('"MANAGED_SCHEMA"', schema), encoding="utf-8")
    if not valid:
        with pytest.raises(ProfileError, match="valid JSON Schema with local references"):
            load_profile(profile_dir)
        return

    configured = load_profile(profile_dir).config.tool_output_schemas["execute_skill_script"]
    assert managed_skill_output_matches("1.0000000000000001", configured)
    assert not managed_skill_output_matches("1.0000000000000002", configured)


@pytest.mark.parametrize(
    "members",
    [
        '"tool_output_schemas":{"execute_skill_script":true},"tool_output_schemas":{}',
        '"tool_output_schemas":{},"tool_output_schemas":{"execute_skill_script":true}',
        '"tool_output_schemas":{"execute_skill_script":true,"execute_skill_script":false}',
        '"tool_output_schemas":{"execute_skill_script":false,"execute_skill_script":true}',
    ],
)
def test_duplicate_managed_output_configuration_is_rejected(tmp_path, _shutdown_env, members):
    profile_dir = _write_profile(tmp_path)
    path = profile_dir / "runner.json"
    content = path.read_text(encoding="utf-8").rstrip()
    path.write_text(content[:-1] + "," + members + "}", encoding="utf-8")
    with pytest.raises(ProfileError, match="valid JSON Schema with local references"):
        load_profile(profile_dir)


def test_ordinary_output_configuration_retains_last_member(tmp_path, _shutdown_env):
    profile_dir = _write_profile(tmp_path)
    path = profile_dir / "runner.json"
    content = path.read_text(encoding="utf-8").rstrip()
    path.write_text(
        content[:-1] + ',"tool_output_schemas":{},"tool_output_schemas":{"query_inventory":{"type":"object"}}}',
        encoding="utf-8",
    )
    assert load_profile(profile_dir).config.tool_output_schemas == {"query_inventory": {"type": "object"}}
