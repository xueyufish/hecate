"""Compose the platform Skill boundary for an already-claimed managed Runner action."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import (
    AcceptedDecisionRow,
    ActionIntentRow,
    LeaseRow,
    LocalApprovalRow,
    SubmissionRow,
    TaskStateRow,
)
from hecate_governance.policy import PolicyContext, RevocationReason
from hecate_runtime.accepted_action_step import execution_id_for_action
from hecate_runtime.action_ledger import tool_arguments_digest
from sqlalchemy import Engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from hecate.contracts.execution.identity import IdentityChain
from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.core.composition.durable_platform import create_sync_engine, get_durable_suite
from hecate.core.composition.entry_assembly import build_tool_registry, load_agent_tools
from hecate.core.composition.governance import build_platform_governance
from hecate.core.composition.runtime_port_adapter import ManagedSkillExecution, create_runtime_port
from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.execution.managed_channel import (
    HostContext,
    ManagedChannelError,
    ManagedDeliveryService,
    verify_expected_config,
)
from hecate.execution.skill_catalog import (
    ControllerSkillLoader,
    SkillCatalogFreezeError,
    freeze_controller_skill_catalog,
    validate_skill_dispatch,
)
from hecate.execution.task_authorization import PrincipalTaskAuthorizationPolicy, TaskAuthorizationSurface
from hecate.models.agent_deployment import AgentDeploymentModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.managed_delivery import ManagedDeliveryModel
from hecate.models.run import RunModel
from hecate.models.standalone_enrollment import AdmissionResult, StandaloneEnrollmentModel
from hecate.tools.gateway.connector import is_controlled_connector
from hecate.tools.skill.governance import tool_names
from hecate.tools.skill.loader import SkillNotAdvertisedError

logger = logging.getLogger(__name__)
MANAGED_SKILL_TOOL = "execute_skill_script"
MANAGED_SKILL_RESULT_BYTES = 8192


class _SkillRefusalError(PermissionError):
    pass


@dataclass(frozen=True)
class RunnerSkillRequest:
    """Untrusted lookup keys. All execution facts are resolved server-side."""

    task: BackendRef
    run: BackendRef
    origin: BackendRef
    invocation: str
    fingerprint: str


@dataclass(frozen=True)
class _Claim:
    arguments_digest: str
    holder: str
    fence: int
    claim_token: int


@lru_cache(maxsize=32)
def _runner_engine(url: str) -> Engine:
    return create_sync_engine(url)


def _enrolled_store(host: HostContext) -> Engine:
    # A server operator pins the authoritative ledger per enrollment. An
    # authenticated host cannot change the database or credentials we consult.
    entries = json.loads(os.getenv("HECATE_MANAGED_SKILL_STORES", "{}"))
    url = entries.get(str(host.enrollment_id)) if isinstance(entries, dict) else None
    if not isinstance(url, str) or not url:
        raise _SkillRefusalError("managed Skill execution is unavailable for this enrollment")
    return _runner_engine(url)


def _current_claim(session: Session, request: RunnerSkillRequest) -> _Claim:
    row = session.execute(
        select(ActionIntentRow, LeaseRow, TaskStateRow)
        .select_from(ActionIntentRow)
        .join(LeaseRow, LeaseRow.lease_key == task_dispatch_lease_key(request.task.issuer_domain, request.task.id))
        .join(
            TaskStateRow,
            (TaskStateRow.task_issuer == request.task.issuer_domain) & (TaskStateRow.task_id == request.task.id),
        )
        .where(ActionIntentRow.action_key == request.invocation)
    ).one_or_none()
    if row is None:
        raise _SkillRefusalError("managed Skill claim does not exist")
    action, lease, task = row
    if (
        action.execution_id != request.invocation
        or action.action_name != MANAGED_SKILL_TOOL
        or action.side_effect_class != "non_idempotent_write"
        or (action.task_issuer, action.task_id) != (request.task.issuer_domain, request.task.id)
        or (action.run_issuer, action.run_id) != (request.origin.issuer_domain, request.origin.id)
        or not action.active
        or not action.claim_token
        or action.claim_holder != lease.holder
        or lease.fencing_token < 1
        or lease.expires_at_epoch <= time.time()
        or (task.run_issuer, task.run_id) != (request.run.issuer_domain, request.run.id)
        or task.lifecycle_state != "running"
    ):
        raise _SkillRefusalError("managed Skill claim has no current dispatch lease")
    approval = session.scalar(
        select(LocalApprovalRow).where(
            LocalApprovalRow.approval_ref
            == f"harness:{request.origin.issuer_domain}:{request.origin.id}:{request.invocation}"
        )
    )
    wake = (task.input_payload or {}).get("_wake_grant") or {}
    approval_ref = wake.get("approval_ref")
    if wake.get("tool") != MANAGED_SKILL_TOOL or wake.get("arguments_digest") != action.arguments_digest:
        raise _SkillRefusalError("managed Skill has no matching original wake grant")
    original_approval = (
        session.scalar(select(LocalApprovalRow).where(LocalApprovalRow.approval_ref == approval_ref))
        if isinstance(approval_ref, str)
        else None
    )
    for binding, task_scope in (
        (approval, f"{request.task.issuer_domain}:{request.task.id}"),
        (original_approval, request.task.id),
    ):
        if (
            binding is None
            or binding.revoked
            or binding.judgment != "approved"
            or binding.tool_name != MANAGED_SKILL_TOOL
            or binding.task_ref != task_scope
            or binding.arguments_digest != action.arguments_digest
            or binding.consumed_by_invocation_id != request.invocation
        ):
            raise _SkillRefusalError("managed Skill approval is unavailable for the original action")
        if binding.expires_at is not None:
            from datetime import datetime

            expiry = datetime.fromisoformat(binding.expires_at)
            if expiry.tzinfo is None or expiry.timestamp() <= time.time():
                raise _SkillRefusalError("managed Skill approval has expired")
    return _Claim(action.arguments_digest, lease.holder, lease.fencing_token, action.claim_token)


def _accepted_script(
    engine: Engine, request: RunnerSkillRequest, host: HostContext
) -> tuple[_Claim, str, dict[str, Any]]:
    with Session(engine) as session:
        claim = _current_claim(session, request)
        task = session.get(TaskStateRow, (request.task.issuer_domain, request.task.id))
        payload = task.input_payload if task is not None else None
        host_identity = (payload or {}).get("_host_identity") or {}
        submission = session.scalar(
            select(SubmissionRow).where(
                SubmissionRow.task_issuer == request.task.issuer_domain,
                SubmissionRow.task_id == request.task.id,
                SubmissionRow.subject == host.host_name,
                SubmissionRow.workspace == str(host.workspace_id),
            )
        )
        if submission is None or not host_identity.get("principal"):
            raise _SkillRefusalError("managed Skill admission does not match the authenticated deployment")
        rows = session.scalars(
            select(AcceptedDecisionRow).where(
                AcceptedDecisionRow.issuer_domain == request.origin.issuer_domain,
                AcceptedDecisionRow.run_id == request.origin.id,
            )
        )
        for row in rows:
            record = SqlAcceptedDecisionStore._row_to_record(row)
            for action in record.actions:
                if (
                    execution_id_for_action(record.run_ref, record.decision_step_id, action.action_key)
                    != request.invocation
                ):
                    continue
                domain = action.arguments.get("domain")
                argv = action.arguments.get("argv")
                if (
                    action.tool != MANAGED_SKILL_TOOL
                    or set(action.arguments) != {"domain", "argv"}
                    or not isinstance(domain, str)
                    or domain not in host.managed_scope
                    or domain not in host_identity.get("domains", ())
                    or not isinstance(argv, list)
                    or len(argv) > 16
                    or any(not isinstance(item, str) or len(item) > 256 or "\0" in item for item in argv)
                    or tool_arguments_digest(action.arguments) != claim.arguments_digest
                ):
                    raise _SkillRefusalError("managed Skill arguments do not match the admitted action")
                binding = record.input_refs.get("runner_managed_skill")
                if not isinstance(binding, dict) or set(binding) != {"skill_version", "package_sha256", "script"}:
                    raise _SkillRefusalError("managed Skill decision has no signed script binding")
                return claim, domain, {**binding, "argv": argv}
    raise _SkillRefusalError("managed Skill action is absent from the accepted decision")


def _platform_attempt(delivery: ManagedDeliveryModel, local_run: BackendRef) -> dict[str, Any]:
    accepted = delivery.accepted_refs or {}
    if accepted.get("run_ref") == local_run.to_dict():
        return delivery.run_ref
    for mapping in accepted.get("successor_runs") or []:
        if mapping.get("local_run_ref") == local_run.to_dict():
            return dict(mapping["platform_run_ref"])
    raise _SkillRefusalError("managed Skill run is not an accepted attempt")


async def _resolve_delivery(
    db: AsyncSession, host: HostContext, request: RunnerSkillRequest
) -> tuple[RunModel, RunModel]:
    service = ManagedDeliveryService(db)
    delivery = await service._find_host_delivery(host, request.task.to_dict())
    if delivery is None:
        raise _SkillRefusalError("managed Skill task is not enrolled to this host")
    original = await db.get(RunModel, uuid.UUID(delivery.run_ref["id"]))
    current = await db.get(RunModel, uuid.UUID(_platform_attempt(delivery, request.run)["id"]))
    origin_id = uuid.UUID(_platform_attempt(delivery, request.origin)["id"])
    origin = await db.get(RunModel, origin_id)
    task_id = uuid.UUID(delivery.task_ref["id"])
    if (
        original is None
        or current is None
        or origin is None
        or any(
            run.deleted or run.task_id != task_id or run.workspace_id != host.workspace_id
            for run in (original, current, origin)
        )
        or current.deployment_id != original.deployment_id
        or origin.deployment_id != original.deployment_id
        or current.identity_chain != original.identity_chain
        or origin.identity_chain != original.identity_chain
    ):
        raise _SkillRefusalError("managed Skill run binding is unavailable or inconsistent")
    return original, origin


class _LiveSkillAuthority:
    def __init__(
        self,
        host: HostContext,
        request: RunnerSkillRequest,
        reader: Engine,
        claim: _Claim,
        sessions: async_sessionmaker[AsyncSession],
        revocation: PrincipalLifecycleRevocation,
        domain: str,
        agent_id: uuid.UUID,
        initiator: str | None,
        authorization: tuple[TaskAuthorizationSnapshot, TaskAuthorizationSurface],
        disconnected: Callable[[], Awaitable[bool]],
    ) -> None:
        self.host = host
        self.request = request
        self.reader = reader
        self.claim = claim
        self.sessions = sessions
        self.revocation = revocation
        self.domain = domain
        self.agent_id = agent_id
        self.initiator = initiator
        self.authorization = authorization
        self.disconnected = disconnected

    def _verify_claim(self) -> None:
        with Session(self.reader) as session:
            if _current_claim(session, self.request) != self.claim:
                raise _SkillRefusalError("managed Skill claim lost its original dispatch fence")

    async def verify(self) -> None:
        if await self.disconnected():
            raise _SkillRefusalError("managed Skill caller disconnected")
        await asyncio.to_thread(self._verify_claim)
        async with self.sessions() as session:
            enrollment = await session.get(StandaloneEnrollmentModel, self.host.enrollment_id)
            if (
                enrollment is None
                or enrollment.deleted
                or enrollment.workspace_id != self.host.workspace_id
                or enrollment.admission != AdmissionResult.ADMITTED
                or not enrollment.managed_new_runs
                or self.domain not in (enrollment.managed_scope or ())
            ):
                raise _SkillRefusalError("managed Skill enrollment is no longer active")
            from hecate.execution.trust_roots import TrustRootRegistry

            await TrustRootRegistry(session).resolve(self.host.workspace_id, self.host.trust_root_name)
            await verify_expected_config(self.host, session, reported_fingerprint=self.request.fingerprint)
            grant = await PrincipalTaskAuthorizationPolicy().derive(
                session, workspace_id=self.host.workspace_id, agent_id=self.agent_id, user_id=self.initiator
            )
            if grant is None or (grant.snapshot, grant.surface) != self.authorization:
                raise _SkillRefusalError("managed Skill task authorization changed")
            if (
                await ManagedDeliveryService(session).action_revocation(self.host, self.request.task.to_dict())
                is not None
            ):
                raise _SkillRefusalError("managed Skill task authorization is no longer active")

    async def check_action(self, context: PolicyContext) -> str | None:
        """Revalidate the original claim before the parent and each Gateway action."""
        try:
            await self.verify()
        except Exception:  # noqa: BLE001 - an unreadable authority must deny the dispatch
            return RevocationReason.UNVERIFIED
        return await self.revocation.check_action(context)


async def _authorization(
    db: AsyncSession, run: RunModel, identity: IdentityChain, agent_id: uuid.UUID
) -> tuple[TaskAuthorizationSnapshot, TaskAuthorizationSurface]:
    snapshot = run.execution_snapshot or {}
    if "authorization_snapshot" not in snapshot or "authorization_surface" not in snapshot:
        task_input = await asyncio.to_thread(
            get_durable_suite().store.get_task_input, BackendRef(RefKind.TASK, "hecate", str(run.task_id))
        )
        snapshot = {**(task_input or {}), **snapshot}
    admitted = TaskAuthorizationSnapshot.from_dict(snapshot.get("authorization_snapshot") or {})
    surface = TaskAuthorizationSurface.from_dict(snapshot.get("authorization_surface") or {})
    current = await PrincipalTaskAuthorizationPolicy().derive(
        db, workspace_id=run.workspace_id, agent_id=agent_id, user_id=identity.initiator
    )
    if current is None or admitted != current.snapshot or surface != current.surface:
        raise _SkillRefusalError("managed Skill task authorization changed or was never frozen")
    return admitted, surface


async def _frozen_skill_surface(
    db: AsyncSession, original: RunModel, deployment: AgentDeploymentModel, arguments: dict[str, Any]
) -> tuple[ControllerSkillLoader, Any]:
    version = await db.get(AgentVersionModel, deployment.agent_version_id)
    if (
        version is None
        or version.deleted
        or version.workspace_id != original.workspace_id
        or version.agent_id != deployment.agent_id
    ):
        raise _SkillRefusalError("managed Skill deployment has no immutable AgentVersion")
    original_snapshot = original.execution_snapshot or {}
    version_evidence = {
        "agent_version_id": str(version.id),
        "config_snapshot": version.config_snapshot,
        "ref_manifest": version.ref_manifest,
        "pinned_refs": version.pinned_refs,
    }
    if any(key in original_snapshot and original_snapshot[key] != value for key, value in version_evidence.items()):
        raise _SkillRefusalError("managed Skill frozen Run conflicts with its immutable deployment version")
    config = original_snapshot.get("config_snapshot", version.config_snapshot)
    manifest = original_snapshot.get("ref_manifest", version.ref_manifest)
    snapshot = {"ref_manifest": manifest, "agent_version_id": str(version.id)}
    skill_name, _, script_path = arguments["script"].partition("/")
    if skill_name not in (config.get("skills") or []):
        raise _SkillRefusalError("signed managed Skill is outside the frozen AgentVersion membership")
    # The Task catalog can narrow the published surface. Its pin must also
    # agree with the selected entry in the original AgentVersion manifest.
    pins = [
        entry
        for entry in manifest
        if isinstance(entry, dict)
        and entry.get("resource_type") == "skill"
        and (entry.get("resource_id") or entry.get("name")) == skill_name
    ]
    if len(pins) != 1:
        raise _SkillRefusalError("managed Skill has no unique frozen manifest pin")
    (pin,) = pins
    if (
        f"{pin.get('skill_id')}:{pin.get('version')}" != arguments["skill_version"]
        or pin.get("package_sha256") != arguments["package_sha256"]
    ):
        raise _SkillRefusalError("signed managed Skill conflicts with the original manifest pin")
    catalog = await freeze_controller_skill_catalog(
        db,
        task_id=original.task_id,
        workspace_id=original.workspace_id,
        agent_id=deployment.agent_id,
        agent_version_snapshot={**config, **snapshot},
        # Legacy Runs missing a version ID need the original Task's independent,
        # matching catalog before using the deployment's immutable evidence.
        require_existing="agent_version_id" not in original_snapshot,
    )
    catalog_pin = catalog.pins.get(skill_name)
    if (
        catalog_pin is None
        or f"{catalog_pin['skill_id']}:{catalog_pin['version']}" != arguments["skill_version"]
        or catalog_pin.get("package_sha256") != arguments["package_sha256"]
        or script_path not in catalog_pin["content"].get("scripts", ())
    ):
        raise _SkillRefusalError("signed managed Skill conflicts with the original Task catalog")
    tool_refs = list(config.get("tools") or [])
    loader = ControllerSkillLoader(db, catalog, tools=tool_refs, knowledge_base_ids=config.get("knowledge_base_ids"))
    registry = build_tool_registry(db, workspace_id=original.workspace_id, skill_loader=loader)
    definitions = await load_agent_tools(db, tool_refs, workspace_id=original.workspace_id)
    if not await loader.advertise_script_tool(registry, definitions, set(tool_refs)):
        raise _SkillRefusalError("managed Skill execution is outside the frozen tool surface")
    if await validate_skill_dispatch(
        db, original.workspace_id, config, snapshot, definitions, loader, child_input=True
    ):
        raise _SkillRefusalError("managed Skill capability combination is denied")
    gateway_tools = {name for name in catalog_pin["content"].get("allowed_tools", ()) if is_controlled_connector(name)}
    if not gateway_tools <= tool_names(definitions):
        raise _SkillRefusalError("managed Skill Gateway tools are outside the frozen tool surface")
    return loader, registry


async def execute_runner_skill(
    db: AsyncSession,
    host: HostContext,
    request: RunnerSkillRequest,
    disconnected: Callable[[], Awaitable[bool]],
) -> dict[str, str]:
    """Resolve the exact authorized script and forward one live, governed receipt."""
    try:
        return await _execute_runner_skill(db, host, request, disconnected)
    except (_SkillRefusalError, SkillCatalogFreezeError) as exc:
        logger.info("Managed Skill authorization refused: %s", exc)
        return {"status": "authorization"}
    except (ManagedChannelError, PermissionError, SkillNotAdvertisedError, ValueError, KeyError) as exc:
        logger.info("Managed Skill authorization refused (%s)", type(exc).__name__)
        return {"status": "authorization"}
    except Exception as exc:  # noqa: BLE001 - remote failures carry no sensitive infrastructure detail
        logger.warning("Managed Skill outcome unavailable (%s)", type(exc).__name__)
        return {"status": "unknown"}


async def _execute_runner_skill(
    db: AsyncSession,
    host: HostContext,
    request: RunnerSkillRequest,
    disconnected: Callable[[], Awaitable[bool]],
) -> dict[str, str]:
    if request.task.kind != RefKind.TASK or request.run.kind != RefKind.RUN or request.origin.kind != RefKind.RUN:
        raise _SkillRefusalError("invalid managed Skill reference kinds")
    await verify_expected_config(host, db, reported_fingerprint=request.fingerprint)
    original, origin = await _resolve_delivery(db, host, request)
    reader = _enrolled_store(host)
    claim, domain, arguments = await asyncio.to_thread(_accepted_script, reader, request, host)
    deployment = await db.get(AgentDeploymentModel, original.deployment_id)
    if deployment is None or deployment.deleted or deployment.workspace_id != host.workspace_id:
        raise _SkillRefusalError("managed Skill deployment is unavailable")
    identity_chain = IdentityChain.from_dict(original.identity_chain)
    workload = identity_chain.workload.deployment
    if (workload.issuer_domain, workload.id) != (deployment.issuer_domain, str(deployment.id)) or (
        identity_chain.on_behalf_of is not None
    ):
        raise _SkillRefusalError("managed Skill deployment or delegation is unsupported")
    task_authorization = await _authorization(db, original, identity_chain, deployment.agent_id)
    loader, registry = await _frozen_skill_surface(db, original, deployment, arguments)
    await db.commit()

    principal = {
        "actor": identity_chain.initiator or f"agent:{deployment.agent_id}",
        "agent_principal": identity_chain.principal_id,
        "data_domains": host.managed_scope,
        "deployment_id": str(deployment.id),
        "run_deployment_id": str(deployment.id),
        "task_scope": str(original.task_id),
        "task_ref": str(original.task_id),
        "run_ref": str(origin.id),
    }
    if db.bind is None:
        raise _SkillRefusalError("managed Skill requires authoritative platform persistence")
    authority = _LiveSkillAuthority(
        host,
        request,
        reader,
        claim,
        async_sessionmaker(db.bind, expire_on_commit=False),
        PrincipalLifecycleRevocation(db, deployment.agent_id),
        domain,
        deployment.agent_id,
        identity_chain.initiator,
        task_authorization,
        disconnected,
    )
    await authority.verify()
    governance = build_platform_governance(
        db,
        agent_id=deployment.agent_id,
        workspace_id=host.workspace_id,
        identity=principal,
        task_authorization=task_authorization,
        revocation=authority,
    )
    port = create_runtime_port(
        db,
        None,
        tool_registry=registry,
        workspace_id=host.workspace_id,
        agent_id=deployment.agent_id,
        identity=principal,
        governance=governance,
        skill_bundle_resolver=loader.resolve_script_bundle,
    )
    observed = ManagedSkillExecution()
    context = {
        "invocation_id": request.invocation,
        "task_id": str(original.task_id),
        "run_id": str(origin.id),
        "ledger_owned": True,
    }

    async def watch_authority() -> None:
        while True:
            await asyncio.sleep(0.5)
            await authority.verify()

    execution = asyncio.create_task(
        port.tool_execute_sandbox(MANAGED_SKILL_TOOL, arguments, {**context, "_managed_skill_execution": observed})
    )
    watch = asyncio.create_task(watch_authority())
    try:
        await asyncio.wait((execution, watch), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for operation in (execution, watch):
            if not operation.done():
                operation.cancel()
        await asyncio.gather(execution, watch, return_exceptions=True)

    # The sandbox records the exit code before either receipt recheck. A
    # revocation or simultaneous watch failure can suppress disclosure while
    # the already observed exit code still determines the execution outcome.
    if observed.exit_code is None:
        if not observed.entered:
            if not execution.cancelled():
                execution.result()  # Propagate the original pre-dispatch refusal.
            elif not watch.cancelled():
                watch.result()
        return {"status": "unknown"}
    if observed.exit_code != 0:
        return {"status": "failed"}

    withheld = {"status": "succeeded_withheld"}
    try:
        if execution.cancelled() or not watch.cancelled():
            return withheld
        result = execution.result()
        await authority.verify()
        await loader.resolve_script_bundle(arguments)
        if not await port.authorize_tool_receipt(MANAGED_SKILL_TOOL, arguments, context):
            return withheld
        content = result.get("stdout") if isinstance(result, dict) else None
        if isinstance(content, str) and len(content.encode("utf-8")) <= MANAGED_SKILL_RESULT_BYTES:
            return {"status": "ok", "content": content}
    except Exception as exc:  # noqa: BLE001 - any failed recheck must withhold protected content
        logger.info("Managed Skill receipt withheld (%s)", type(exc).__name__)
    return withheld
