"""Platform-side managed channel (step6/7 managed runner enrollment).

Three faces, one module:

- **authenticate_host** — the channel credential gate: signature/expiry/
  audience via :mod:`hecate.execution.managed_credentials`, then the claims
  must name a live workspace and an ADMITTED enrollment with
  ``managed_new_runs`` whose host identity matches the credential subject.
  Client-asserted fields are ignored by design — authorization comes only
  from the verified credential plus the enrollment row.
- **ManagedDeliveryService** — the single writer of ``managed_deliveries``.
  A delivery row is the persisted dispatch intent (the outbox property:
  intent exists before the host acts); the host pulls batches by row-id
  cursor and acknowledges with its local task/run references. Redelivery
  after a lost response is how reconciliation works — the host's idempotent
  accept makes it harmless, and ``accept`` rejects a conflicting mapping.
- **ManagedProjectionService** — the receive side of the event mirror: the
  host uploads durable-log envelopes; projection deduplicates on event_id
  (the read model's unique index), maps the host's local task references to
  platform runs through the delivery's accepted mapping, and updates only
  the platform Run projection. Nothing here ever writes back to the host.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.execution.managed_credentials import (
    Claims,
    CredentialError,
    issue_credential,
    lease_claims,
    verify_credential,
)
from hecate.models.managed_delivery import ManagedDeliveryModel
from hecate.models.standalone_enrollment import AdmissionResult, StandaloneEnrollmentModel

if TYPE_CHECKING:
    from hecate.execution.wake_authorization import WakeAuthority

DELIVERY_PENDING = "pending"
DELIVERY_DELIVERED = "delivered"

# Event families the host may project (the mirror's allowlist; everything
# else in the host's log stays authoritative there).
PROJECTABLE_EVENT_TYPES = frozenset(
    {"task_submitted", "task_state", "command_recorded", "command_state", "run_terminal"}
)


class ManagedChannelError(Exception):
    """Managed channel failure (4xx semantics on the channel API)."""


class CredentialAuthenticationError(ManagedChannelError):
    """Missing/invalid/expired channel credential (401 semantics)."""


class EnrollmentNotActiveError(ManagedChannelError):
    """The enrollment is not admitted for managed new runs (403 semantics)."""


class ConfigDriftError(ManagedChannelError):
    """The host's reported configuration fingerprint fails the operator
    expectation armed on its trust root (new work stops; evidence upload
    is not gated by this check)."""


class DeliveryConflictError(ManagedChannelError):
    """An accept maps a delivery to different local references (409 semantics)."""


class KillSwitchFrozenError(ManagedChannelError):
    """A kill switch freeze stops new work for this host (403 semantics).

    Raised at the work-delivery boundary (pull and accept) and at delivery
    queueing: no lease is issued, no delivery is handed over and no accept
    is recorded while the workspace, the delivery's agent or its deployment
    is frozen. Evidence upload stays open. An offline host converges through
    its lease expiry: the lease it last pulled is single-use per protected
    action and bounded by the lease TTL / staleness window, so after at most
    one already-issued lease the managed profile refuses every further
    protected action until a pull succeeds again.
    """


@dataclass(frozen=True)
class HostContext:
    """The verified host identity behind one channel request.

    ``managed_scope`` is the enrollment's operator-controlled data-domain
    allowlist; it travels with the host so pull responses can carry it
    inside the issued lease (step6b). ``lease_policy`` is the enrollment's
    operator-controlled lease posture; its ``policy_version`` is signed
    into every issued lease so the host can reject leases minted under an
    operator policy it has not adopted (step7 managed lease profile).
    """

    workspace_id: uuid.UUID
    enrollment_id: uuid.UUID
    deployment_domain: str
    host_name: str
    claims: Claims
    managed_scope: list[str]
    lease_policy: dict[str, Any]
    trust_root_name: str = ""


async def authenticate_host(
    db: AsyncSession,
    token: dict[str, Any],
    *,
    secrets_by_issuer: dict[str, bytes],
    now: datetime | None = None,
) -> HostContext:
    """Verify a channel credential and bind it to an admitted enrollment.

    ``secrets_by_issuer`` maps issuer domain -> provisioned signing secret
    (operator material; the platform stores digests only). After signature/
    expiry/audience verification the claims' ``tenant`` must name a live
    workspace and the (iss, sub) pair must match one ADMITTED enrollment
    with ``managed_new_runs`` set — a revoked or de-opted enrollment fails
    here on every request, reconnect included.
    """

    iss = token.get("iss")
    if not isinstance(iss, str):
        raise CredentialAuthenticationError("credential missing issuer")
    secret = secrets_by_issuer.get(iss)
    if secret is None:
        raise CredentialAuthenticationError(f"no provisioned secret for issuer {iss!r}")
    try:
        claims = verify_credential(token, secret, now=now)
    except CredentialError as exc:
        raise CredentialAuthenticationError(str(exc)) from exc

    if claims.tenant is None:
        raise CredentialAuthenticationError("credential carries no workspace (tenant) claim")
    try:
        workspace_id = uuid.UUID(claims.tenant)
    except ValueError as exc:
        raise CredentialAuthenticationError("credential tenant is not a workspace id") from exc

    enrollments = (
        (
            await db.execute(
                select(StandaloneEnrollmentModel).where(
                    StandaloneEnrollmentModel.workspace_id == workspace_id,
                    StandaloneEnrollmentModel.deleted.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    from hecate.execution.trust_roots import TrustRootNotFoundError, TrustRootRegistry

    root_registry = TrustRootRegistry(db)
    for enrollment in enrollments:
        host_ref = enrollment.host_identity_ref or {}
        if host_ref.get("issuer_domain") == claims.iss and host_ref.get("id") == claims.sub:
            if enrollment.admission is not AdmissionResult.ADMITTED or not enrollment.managed_new_runs:
                raise EnrollmentNotActiveError("enrollment is not admitted for managed new runs; new work is refused")
            # Reconnect re-verification (plan step7): the enrollment's trust
            # root must still resolve non-revoked — a revoked root refuses
            # every channel request, reconnect included.
            root_name = str(host_ref.get("name") or "")
            try:
                await root_registry.resolve(workspace_id, root_name)
            except TrustRootNotFoundError as exc:
                raise EnrollmentNotActiveError(
                    f"trust root {root_name!r} is revoked or unresolvable; re-verification failed"
                ) from exc
            return HostContext(
                workspace_id=workspace_id,
                enrollment_id=enrollment.id,
                deployment_domain=str(host_ref.get("name") or claims.iss),
                host_name=str(host_ref.get("id") or claims.sub),
                claims=claims,
                managed_scope=list(enrollment.managed_scope or []),
                lease_policy=dict(enrollment.lease_policy or {}),
                trust_root_name=root_name,
            )
    raise CredentialAuthenticationError("credential does not match an enrolled host identity")


def issue_lease_for(host: HostContext, secret: bytes, *, ttl_seconds: float) -> dict[str, Any]:
    """One authorization lease for the verified host (pull responses carry it).

    The lease carries the enrollment's managed scope: the operator-declared
    data domains protected actions may address until the next pull, and the
    posture's policy version. An explicitly declared host version refuses
    version-less leases; legacy hosts still enforce scope and expiry.
    """

    window = host.lease_policy.get("max_staleness_seconds")
    if window is not None:
        ttl_seconds = min(ttl_seconds, float(window))
    lease, _nonce = lease_claims(
        secret,
        iss=host.claims.iss,
        deployment_domain=host.deployment_domain,
        sub=host.claims.sub,
        ttl_seconds=ttl_seconds,
        scope=host.managed_scope,
        tenant=str(host.workspace_id),
        policy_version=host.lease_policy.get("policy_version"),
    )
    return lease


async def assert_host_not_frozen(host: HostContext, db: AsyncSession) -> None:
    """Kill switch gate for the host's workspace (M2-T4 work-delivery boundary).

    The host credential names the tenant; a workspace freeze therefore
    stops every delivery, command and lease for the host. An unreadable
    freeze state refuses as well (fail closed).
    """

    from hecate.execution.governance_revocation import KillSwitchStateUnavailableError, read_freeze_verdict

    try:
        verdict = await read_freeze_verdict(db, workspace_id=host.workspace_id, agent_id=None, deployment_id=None)
    except KillSwitchStateUnavailableError as exc:
        raise KillSwitchFrozenError("kill switch state could not be verified; new work is refused") from exc
    if verdict.frozen:
        raise KillSwitchFrozenError(
            f"{verdict.reason} is active; deliveries, commands and leases are refused until the freeze is released"
        )


async def verify_expected_config(
    host: HostContext,
    db: AsyncSession,
    *,
    reported_fingerprint: str | None,
) -> None:
    """Work-delivery boundary gate (pull/accept): kill switch, then configuration.

    Two refusals, both closing new work: a kill switch freeze on the host's
    workspace (:func:`assert_host_not_frozen`), and a configuration
    fingerprint that fails the operator expectation armed on the trust
    root. Neither gates evidence upload routes.
    """

    await assert_host_not_frozen(host, db)

    from hecate.execution.trust_roots import TrustRootRegistry

    if not host.trust_root_name:
        return
    root = await TrustRootRegistry(db).peek(host.workspace_id, host.trust_root_name)
    if root is None:
        return
    reason = TrustRootRegistry(db).expected_config_mismatch(root, reported_fingerprint)
    if reason is not None:
        raise ConfigDriftError(reason)


def issue_channel_credential_for(
    secret: bytes,
    *,
    issuer_domain: str,
    host_id: str,
    workspace_id: uuid.UUID,
    ttl_seconds: float,
) -> dict[str, Any]:
    """One channel credential (registration success / rotation responses)."""

    token, _nonce = issue_credential(
        secret,
        iss=issuer_domain,
        sub=host_id,
        ttl_seconds=ttl_seconds,
        tenant=str(workspace_id),
    )
    return token


class ManagedDeliveryService:
    """Single writer of ``managed_deliveries`` (persisted dispatch intent)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def queue_delivery(
        self,
        *,
        workspace_id: uuid.UUID,
        enrollment_id: uuid.UUID,
        delivery_id: uuid.UUID,
        task_ref: dict[str, Any],
        run_ref: dict[str, Any],
        input_payload: dict[str, Any],
    ) -> ManagedDeliveryModel:
        # M2-T4: a frozen scope queues no dispatch intent. The workspace
        # gate runs first; the input payload's agent/deployment (server
        # written on the platform side) decides the finer scopes.
        await self.assert_scope_not_frozen(workspace_id, input_payload=input_payload)
        row = ManagedDeliveryModel(
            enrollment_id=enrollment_id,
            workspace_id=workspace_id,
            task_ref=dict(task_ref),
            run_ref=dict(run_ref),
            input_payload=dict(input_payload),
            state=DELIVERY_PENDING,
        )
        self._session.add(row)
        await self._session.flush()
        # The row's id IS the delivery id used on the wire (cursor + dedup).
        row.delivery_ref = {"issuer_domain": "hecate", "id": str(row.id)}
        await self._session.flush()
        return row

    async def pull_batch(
        self,
        *,
        enrollment_id: uuid.UUID,
        cursor: str | None = None,
        limit: int = 50,
    ) -> list[ManagedDeliveryModel]:
        """Deliveries created after the cursor (ISO timestamp), oldest first.

        The cursor is best-effort batching; correctness comes from the
        host-side dedup (a redelivered row is answered from the idempotent
        accept record, never executed again).
        """

        stmt = select(ManagedDeliveryModel).where(
            ManagedDeliveryModel.enrollment_id == enrollment_id,
            ManagedDeliveryModel.deleted.is_(False),
            ManagedDeliveryModel.accepted_refs.is_(None),
        )
        # The timestamp cursor is advisory. An unacknowledged intent must
        # remain deliverable even after response loss or a late DB commit.
        if cursor and cursor != "0":
            _parse_cursor(cursor)
        # Count only eligible deliveries. A frozen prefix remains pending and
        # must not starve unrelated agents sharing this host.
        if limit <= 0:
            return []
        rows: list[ManagedDeliveryModel] = []
        pending = await self._session.stream_scalars(
            stmt.order_by(ManagedDeliveryModel.created_at, ManagedDeliveryModel.id).execution_options(yield_per=limit)
        )
        try:
            async for row in pending:
                if await self._delivery_frozen(row):
                    continue
                rows.append(row)
                if len(rows) == limit:
                    break
        finally:
            await pending.close()
        return rows

    async def accept(
        self,
        *,
        delivery_row_id: uuid.UUID,
        local_task_ref: dict[str, Any],
        local_run_ref: dict[str, Any],
        host: HostContext | None = None,
    ) -> ManagedDeliveryModel:
        """Record the host's accept receipt; idempotent, conflict-rejecting.

        The same local references re-acknowledge harmlessly (lost response);
        different references for one delivery mean the host mapped it twice —
        rejected instead of overwritten.
        """

        row = await self._session.get(ManagedDeliveryModel, delivery_row_id, with_for_update=True)
        if (
            row is None
            or row.deleted
            or (host is not None and (row.enrollment_id != host.enrollment_id or row.workspace_id != host.workspace_id))
        ):
            raise ManagedChannelError(f"delivery {delivery_row_id} not found")
        if row.state == DELIVERY_DELIVERED:
            accepted = row.accepted_refs or {}
            if accepted.get("task_ref") != local_task_ref or accepted.get("run_ref") != local_run_ref:
                raise DeliveryConflictError(
                    f"delivery {delivery_row_id} is already accepted with different local references"
                )
            return row
        # M2-T4: a frozen agent or deployment takes no new accept; the
        # pending intent stays pending for redelivery after the release.
        if await self._delivery_frozen(row):
            raise KillSwitchFrozenError(
                f"delivery {delivery_row_id} is held: its agent or deployment kill switch is active"
            )
        row.state = DELIVERY_DELIVERED
        row.accepted_refs = {"task_ref": dict(local_task_ref), "run_ref": dict(local_run_ref)}
        row.accepted_at = _utc_now()
        await self._session.flush()
        return row

    async def get_by_task_ref(
        self,
        workspace_id: uuid.UUID,
        task_ref: dict[str, Any],
        *,
        enrollment_id: uuid.UUID | None = None,
    ) -> ManagedDeliveryModel | None:
        """The delivery that carries one platform task (host mapping lookups)."""

        stmt = select(ManagedDeliveryModel).where(
            ManagedDeliveryModel.workspace_id == workspace_id,
            ManagedDeliveryModel.deleted.is_(False),
        )
        if enrollment_id is not None:
            stmt = stmt.where(ManagedDeliveryModel.enrollment_id == enrollment_id)
        rows = (await self._session.execute(stmt)).scalars().all()
        matches = [
            row
            for row in rows
            if row.task_ref.get("id") == task_ref.get("id")
            and row.task_ref.get("issuer_domain") == task_ref.get("issuer_domain")
        ]
        if len(matches) > 1:
            raise ManagedChannelError("platform task is assigned to multiple managed enrollments")
        return matches[0] if matches else None

    async def action_revocation(self, host: HostContext, local_task_ref: dict[str, Any]) -> str | None:
        """Resolve action scope from a host's accepted platform Run binding."""
        from hecate_governance.policy import PolicyContext

        from hecate.execution.governance_revocation import (
            REVOCATION_UNVERIFIED,
            PrincipalLifecycleRevocation,
            uuid_or_none,
        )
        from hecate.models.run import RunModel

        delivery = await self._find_host_delivery(host, local_task_ref)
        if delivery is None:
            return REVOCATION_UNVERIFIED
        run_id = uuid_or_none(delivery.run_ref.get("id"))
        run = await self._session.get(RunModel, run_id) if run_id is not None else None
        if run is None or run.deleted or run.workspace_id != host.workspace_id:
            return REVOCATION_UNVERIFIED
        return await PrincipalLifecycleRevocation(self._session).check_action(
            PolicyContext(
                principal=None,
                tool_name="",
                arguments={},
                arguments_digest="",
                workspace_id=str(run.workspace_id),
                task_ref=str(run.task_id),
                deployment_id=str(run.deployment_id),
            )
        )

    async def _bound_authority(
        self, delivery: ManagedDeliveryModel, platform_run_ref: dict[str, Any], *, require_current: bool = False
    ) -> WakeAuthority:
        from hecate.execution.governance_revocation import uuid_or_none
        from hecate.execution.wake_authorization import UNVERIFIED, WakeAuthority, read_task_authority
        from hecate.models.run import RunModel

        task_id = uuid_or_none(delivery.task_ref.get("id"))
        run_id = uuid_or_none(platform_run_ref.get("id"))
        if task_id is None or run_id is None:
            return WakeAuthority(UNVERIFIED)
        runs = select(RunModel.id, RunModel.deployment_id).where(
            RunModel.workspace_id == delivery.workspace_id, RunModel.task_id == task_id
        )
        if require_current:
            runs = runs.order_by(RunModel.attempt_no.desc()).limit(1)
        else:
            runs = runs.where(RunModel.id == run_id)
        bound = (await self._session.execute(runs)).one_or_none()
        if bound is None or bound.id != run_id:
            return WakeAuthority(UNVERIFIED)
        authority = await read_task_authority(
            self._session, workspace_id=delivery.workspace_id, task_id=task_id, run_id=run_id
        )
        if authority.reason is None and await self._delivery_frozen(delivery, deployment_id=bound.deployment_id):
            return WakeAuthority(UNVERIFIED)
        return authority

    async def wake_command_authority(
        self, host: HostContext, command: Any, local_task_ref: dict[str, Any], local_run_ref: dict[str, Any] | None
    ) -> WakeAuthority:
        """Read wake authority for this enrollment's current accepted attempt."""
        from hecate.contracts.execution.durable import CommandState, ControlCommandKind
        from hecate.execution.wake_authorization import UNVERIFIED, WakeAuthority

        if (
            command is None
            or command.extra.get("workspace_id") != str(host.workspace_id)
            or command.state is not CommandState.REQUESTED
            or command.kind not in (ControlCommandKind.PROVIDE_INPUT, ControlCommandKind.RESUME)
            or command.run_ref is None
            or local_run_ref is None
            or not await self.validate_command_receipt(
                host, command=command, local_task_ref=local_task_ref, local_run_ref=local_run_ref
            )
        ):
            return WakeAuthority(UNVERIFIED)
        delivery = await self._find_host_delivery(host, local_task_ref)
        if delivery is None or not _same_ref(delivery.task_ref, command.task_ref.to_dict()):
            return WakeAuthority(UNVERIFIED)
        return await self._bound_authority(delivery, command.run_ref.to_dict(), require_current=True)

    async def associate_attempt(
        self,
        host: HostContext,
        *,
        local_task_ref: dict[str, Any],
        local_run_ref: dict[str, Any],
        starting_execution: bool = False,
    ) -> dict[str, Any]:
        """Persist the platform mapping for a host attempt before execution facts arrive."""

        delivery = await self._find_host_delivery(host, local_task_ref)
        if delivery is None or delivery.accepted_refs is None:
            raise ManagedChannelError("no accepted delivery maps the host's local task reference")
        if starting_execution:
            await assert_host_not_frozen(host, self._session)
            if await self._delivery_frozen(delivery):
                raise KillSwitchFrozenError("the accepted delivery is frozen; managed execution is held")
            authority = await self._bound_authority(delivery, delivery.run_ref)
            if authority.reason is not None:
                raise ManagedChannelError(f"managed execution held: {authority.reason}")

        async def authorized_ref(platform_ref: dict[str, Any]) -> dict[str, Any]:
            if starting_execution:
                verdict = await self._bound_authority(delivery, platform_ref, require_current=True)
                if verdict.reason is not None:
                    raise ManagedChannelError(f"managed execution held: {verdict.reason}")
            return platform_ref

        accepted = dict(delivery.accepted_refs)
        if accepted.get("task_ref") != local_task_ref:
            raise ManagedChannelError("attempt task reference does not match the accepted delivery")
        if accepted.get("run_ref") == local_run_ref:
            return await authorized_ref(dict(delivery.run_ref))

        successors = list(accepted.get("successor_runs") or [])
        for mapping in successors:
            if mapping.get("local_run_ref") == local_run_ref:
                return await authorized_ref(dict(mapping["platform_run_ref"]))

        from hecate.contracts.execution.identity import IdentityChain
        from hecate.contracts.execution.references import BackendRef, RefKind
        from hecate.execution.task_run_registry import TaskRunRegistry
        from hecate.models.run import RunModel

        try:
            local_run = BackendRef.from_dict(local_run_ref)
            if local_run.kind is not RefKind.RUN:
                raise ValueError("local_run_ref must identify a run")
            original = await self._session.get(RunModel, uuid.UUID(delivery.run_ref["id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ManagedChannelError("accepted delivery has an invalid platform run reference") from exc
        if original is None or original.workspace_id != host.workspace_id or original.deleted:
            raise ManagedChannelError("accepted delivery's platform run is unavailable")

        registry = TaskRunRegistry(self._session)
        run = await registry.import_observation_run(
            task_id=original.task_id,
            workspace_id=host.workspace_id,
            deployment_id=original.deployment_id,
            identity_chain=IdentityChain.from_dict(original.identity_chain),
            backend_run_ref=local_run,
            local_source={"issuer_domain": local_run.issuer_domain, "local_run_id": local_run.id},
        )
        mapping = {
            "local_run_ref": local_run.to_dict(),
            "platform_run_ref": {"kind": "run", "issuer_domain": "hecate", "id": str(run.id)},
        }
        successors.append(mapping)
        delivery.accepted_refs = {**accepted, "successor_runs": successors}
        await self._session.flush()
        return await authorized_ref(dict(mapping["platform_run_ref"]))

    async def command_for_host(self, host: HostContext, command: Any) -> dict[str, Any] | None:
        """Translate one platform command into the accepted host-local references."""
        from hecate.execution.task_input import TASK_LIVE_INPUT_SCHEMA_REF

        # A poll may see a command before the local service rejects it.
        if command.payload_schema_ref == TASK_LIVE_INPUT_SCHEMA_REF:
            return None
        delivery = await self.get_by_task_ref(
            host.workspace_id,
            command.task_ref.to_dict(),
            enrollment_id=host.enrollment_id,
        )
        if delivery is None or delivery.accepted_refs is None:
            return None
        accepted = delivery.accepted_refs
        platform_run_ref = command.run_ref.to_dict() if command.run_ref is not None else None
        local_run_ref = None
        if platform_run_ref is not None:
            if _same_ref(platform_run_ref, delivery.run_ref):
                local_run_ref = accepted.get("run_ref")
            else:
                for mapping in accepted.get("successor_runs") or []:
                    if _same_ref(platform_run_ref, mapping.get("platform_run_ref") or {}):
                        local_run_ref = mapping.get("local_run_ref")
                        break
                if local_run_ref is None:
                    return None
        return {
            "command": command.to_dict(),
            "local_task_ref": accepted.get("task_ref"),
            "local_run_ref": local_run_ref,
        }

    async def validate_command_receipt(
        self,
        host: HostContext,
        *,
        command: Any,
        local_task_ref: dict[str, Any],
        local_run_ref: dict[str, Any] | None,
    ) -> bool:
        """Check that a host receipt belongs to this enrollment's task mapping."""

        mapped = await self.command_for_host(host, command)
        return bool(
            mapped is not None
            and mapped["local_task_ref"] == local_task_ref
            and mapped["local_run_ref"] == local_run_ref
        )

    async def assert_scope_not_frozen(
        self, workspace_id: uuid.UUID, *, input_payload: dict[str, Any] | None = None
    ) -> None:
        """Refuse a dispatch intent for a frozen workspace, agent or deployment (M2-T4).

        The agent and deployment come from the platform-written input
        payload (``agent_id`` / ``deployment_id``); an unreadable freeze
        state refuses as well.
        """

        from hecate.execution.governance_revocation import (
            KillSwitchStateUnavailableError,
            read_freeze_verdict,
            uuid_or_none,
        )

        payload = input_payload or {}
        try:
            verdict = await read_freeze_verdict(
                self._session,
                workspace_id=workspace_id,
                agent_id=uuid_or_none(payload.get("agent_id")),
                deployment_id=uuid_or_none(payload.get("deployment_id")),
            )
        except KillSwitchStateUnavailableError as exc:
            raise KillSwitchFrozenError("kill switch state could not be verified; delivery refused") from exc
        if verdict.frozen:
            raise KillSwitchFrozenError(f"{verdict.reason} is active; delivery refused until the freeze is released")

    async def _delivery_frozen(self, row: ManagedDeliveryModel, *, deployment_id: uuid.UUID | None = None) -> bool:
        """Whether the delivery's agent or deployment is frozen (M2-T4).

        The scope is the platform-written ``input_payload`` the delivery
        was queued with (``agent_id`` / ``deployment_id``); when it lacks
        them, the platform run's admitted deployment supplies both. A
        delivery carrying no agent/deployment identity is governed by the
        workspace freeze alone (the pull/accept gate). An unreadable freeze
        state holds the delivery.
        """

        from hecate.execution.governance_revocation import (
            KillSwitchStateUnavailableError,
            read_freeze_verdict,
            uuid_or_none,
        )
        from hecate.models.agent_deployment import AgentDeploymentModel
        from hecate.models.run import RunModel

        payload = row.input_payload or {}
        agent_id = None if deployment_id is not None else uuid_or_none(payload.get("agent_id"))
        deployment_id = deployment_id or uuid_or_none(payload.get("deployment_id"))
        if deployment_id is None:
            run_id = uuid_or_none((row.run_ref or {}).get("id"))
            resolved = (
                await self._session.execute(
                    select(RunModel.deployment_id).where(
                        RunModel.id == run_id, RunModel.workspace_id == row.workspace_id, RunModel.deleted.is_(False)
                    )
                )
            ).scalar_one_or_none()
            deployment_id = resolved
        if agent_id is None and deployment_id is not None:
            agent_id = (
                await self._session.execute(
                    select(AgentDeploymentModel.agent_id).where(
                        AgentDeploymentModel.id == deployment_id, AgentDeploymentModel.deleted.is_(False)
                    )
                )
            ).scalar_one_or_none()
        if agent_id is None and deployment_id is None:
            return False
        try:
            verdict = await read_freeze_verdict(
                self._session, workspace_id=row.workspace_id, agent_id=agent_id, deployment_id=deployment_id
            )
        except KillSwitchStateUnavailableError:
            return True
        return verdict.frozen

    async def _find_host_delivery(
        self,
        host: HostContext,
        local_task_ref: dict[str, Any],
    ) -> ManagedDeliveryModel | None:
        local_id = local_task_ref.get("id")
        if not isinstance(local_id, str) or not local_id:
            return None
        rows = (
            (
                await self._session.execute(
                    select(ManagedDeliveryModel).where(
                        ManagedDeliveryModel.enrollment_id == host.enrollment_id,
                        ManagedDeliveryModel.workspace_id == host.workspace_id,
                        ManagedDeliveryModel.accepted_refs["task_ref"]["id"].as_string() == local_id,
                        ManagedDeliveryModel.deleted.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        matches = [row for row in rows if (row.accepted_refs or {}).get("task_ref") == local_task_ref]
        return matches[0] if len(matches) == 1 else None


class ManagedProjectionService:
    """Project host-uploaded envelopes into the platform read model.

    Dedup is per event_id (the read model's unique index); the host's local
    task reference maps to the platform run through the delivery's accepted
    mapping, so the platform's own Run rows are updated, never the host's.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _find_accepted_delivery(
        self, host: HostContext, local_task_ref: dict[str, Any]
    ) -> ManagedDeliveryModel | None:
        """The delivery whose accepted mapping names the host's local task.

        Preview-profile lookup scoped to the enrollment (deliveries per host
        are few); an index follows the production profile.
        """

        rows = (
            (
                await self._session.execute(
                    select(ManagedDeliveryModel).where(
                        ManagedDeliveryModel.enrollment_id == host.enrollment_id,
                        ManagedDeliveryModel.deleted.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            accepted = row.accepted_refs or {}
            task_ref = accepted.get("task_ref") or {}
            if task_ref.get("id") == local_task_ref.get("id") and task_ref.get("issuer_domain") == local_task_ref.get(
                "issuer_domain"
            ):
                return row
        return None

    async def project_batch(
        self,
        host: HostContext,
        envelopes: list[dict[str, Any]],
        *,
        local_task_ref: dict[str, Any],
    ) -> dict[str, Any]:
        from hecate.execution.governance_events import PlatformEventService

        delivery = await self._find_accepted_delivery(host, local_task_ref)
        if delivery is None or delivery.accepted_refs is None:
            raise ManagedChannelError("no accepted delivery maps the host's local task reference")

        platform_run_ref = self._platform_run_ref(delivery, envelopes)
        platform_run_id = uuid.UUID(platform_run_ref["id"]) if platform_run_ref else None

        projected, skipped = 0, 0
        fresh: list[dict[str, Any]] = []
        events = PlatformEventService(self._session)
        for envelope in envelopes:
            if envelope.get("task_ref") != delivery.accepted_refs.get("task_ref"):
                raise ManagedChannelError("event task/run does not match the accepted delivery")
            if self._platform_run_ref(delivery, [envelope]) != platform_run_ref:
                raise ManagedChannelError("event run does not match the associated host attempt")
            from hecate.contracts.execution.events import EventEnvelope, validate_governance_event

            try:
                validate_governance_event(EventEnvelope.from_dict(envelope))
            except (ValueError, KeyError, TypeError) as exc:
                raise ManagedChannelError("invalid governance event envelope") from exc
            if envelope.get("event_id") is None:
                skipped += 1
                continue
            stored = _rebind_envelope(envelope, platform_run_id=platform_run_id)
            existing = await events.find_by_event_id(envelope["event_id"])
            if existing is not None:
                expected_digest = (existing.extra.get("detail_ns") or {}).get("host_origin", {}).get("event_digest")
                if (
                    existing.run_ref != stored.run_ref
                    or existing.task_ref != stored.task_ref
                    or existing.payload != stored.payload
                    or existing.actor != stored.actor
                    or existing.source != stored.source
                    or (
                        expected_digest is not None
                        and expected_digest != stored.extra["detail_ns"]["host_origin"]["event_digest"]
                    )
                ):
                    raise ManagedChannelError("event_id replay conflicts with recorded host facts")
                skipped += 1
                continue
            from hecate.execution.governance_events import PlatformEventConflictError

            try:
                await events.append_resequenced(stored, workspace_id=host.workspace_id)
            except PlatformEventConflictError as exc:
                raise DeliveryConflictError(str(exc)) from exc
            fresh.append(envelope)
            projected += 1
        await self._update_run_projection(host, local_task_ref, fresh, platform_run_id=platform_run_id)
        await self._session.commit()
        return {"projected": projected, "skipped_duplicates": skipped}

    @staticmethod
    def _platform_run_ref(
        delivery: ManagedDeliveryModel,
        envelopes: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Resolve a host-local run only through a previously persisted association."""

        if not envelopes:
            return None
        local_run_ref = envelopes[0].get("run_ref")
        accepted = delivery.accepted_refs or {}
        if local_run_ref == accepted.get("run_ref"):
            return delivery.run_ref
        for mapping in accepted.get("successor_runs") or []:
            if mapping.get("local_run_ref") == local_run_ref:
                return mapping.get("platform_run_ref")
        raise ManagedChannelError("host attempt has no platform association")

    async def _update_run_projection(
        self,
        host: HostContext,
        local_task_ref: dict[str, Any],
        envelopes: list[dict[str, Any]],
        *,
        platform_run_id: uuid.UUID | None,
    ) -> None:
        """Fold the host's latest task_state/run_terminal payloads into the Run projection."""

        delivery = await self._find_accepted_delivery(host, local_task_ref)
        if delivery is None or platform_run_id is None:
            return
        from hecate.execution.task_run_registry import TaskRunRegistry
        from hecate.models.run import RunModel

        run = (
            await self._session.execute(
                select(RunModel)
                .where(
                    RunModel.id == platform_run_id,
                    RunModel.workspace_id == host.workspace_id,
                    RunModel.deleted.is_(False),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if run is None:
            return
        merged = dict(run.projection or {})
        cursors = dict(merged.get("source_cursors") or {})
        for envelope in sorted(envelopes, key=lambda e: e["source_sequence"]):
            source = str(envelope.get("source"))
            sequence = envelope["source_sequence"]
            if sequence <= cursors.get(source, 0):
                continue
            cursors[source] = sequence
            payload = envelope.get("payload") or {}
            event_type = payload.get("event_type")
            if merged.get("state") in {"succeeded", "failed", "cancelled"} and not (
                event_type == "run_terminal" and payload.get("status") == merged.get("state")
            ):
                continue  # late/replayed observations never reopen a terminal run
            if event_type == "task_state":
                merged["state"] = payload.get("state")
            elif event_type == "run_terminal":
                merged.update(
                    {
                        "state": payload.get("status", "unknown"),
                        "error": payload.get("error"),
                        "result_preview": str(payload.get("content") or "")[:2000],
                    }
                )
        merged["source_cursors"] = cursors
        await TaskRunRegistry(self._session).update_projection(run.id, host.workspace_id, projection=merged)


def _rebind_envelope(envelope: dict[str, Any], *, platform_run_id: uuid.UUID | None):
    """Rebind one host envelope to the platform run for read-model storage."""

    from dataclasses import replace

    from hecate.contracts.execution.durable import canonical_request_digest
    from hecate.contracts.execution.events import EventEnvelope
    from hecate.contracts.execution.references import run_ref as mk_run_ref
    from hecate.contracts.execution.references import task_ref as mk_task_ref

    envelope = dict(envelope)
    task_part = envelope.get("task_ref") or {}
    run_part = envelope.get("run_ref") or {}
    new_task = mk_task_ref(str(task_part.get("issuer_domain") or "host"), str(task_part.get("id") or ""))
    new_run = (
        mk_run_ref(str(run_part.get("issuer_domain") or "host"), str(run_part.get("id") or ""))
        if platform_run_id is None
        else mk_run_ref("hecate", str(platform_run_id))
    )
    stored = EventEnvelope.from_dict(envelope)
    return replace(
        stored,
        task_ref=new_task,
        run_ref=new_run,
        source_sequence=stored.source_sequence,
        extra={
            **stored.extra,
            "detail_ns": {
                **(stored.extra.get("detail_ns") or {}),
                "host_origin": {
                    "source_sequence": stored.source_sequence,
                    "event_digest": canonical_request_digest({k: v for k, v in envelope.items() if k != "received_at"}),
                },
            },
        },
    )


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _same_ref(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Compare named references while tolerating omitted kind in legacy rows."""

    return all(left.get(key) == right.get(key) for key in ("issuer_domain", "id"))


def _parse_cursor(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ManagedChannelError(f"unparsable pull cursor {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed
