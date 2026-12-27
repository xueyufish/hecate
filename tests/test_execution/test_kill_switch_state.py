"""Kill switch freeze state: persistence, stacking, management and ``check_action`` (M2-T4).

Covers K01 (three granularities persisted), K02 (forged scopes and
unverifiable state fail closed), K03 (idempotent management with real audit
receipts), K11 (stacked freezes and partial release) and the shared
``RevocationView.check_action`` contract the T3 pipeline calls at the
Hard Deny layer.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from hecate_governance.action import ActionDecision
from hecate_governance.policy import GovernanceService, PolicyContext, PolicyOutcome, PolicyProfile
from sqlalchemy import select, update

from hecate.execution.governance_revocation import (
    KILL_SWITCH_AGENT,
    KILL_SWITCH_DEPLOYMENT,
    KILL_SWITCH_WORKSPACE,
    PRINCIPAL_REVOKED,
    REVOCATION_UNVERIFIED,
    KillSwitchStateUnavailableError,
    PrincipalLifecycleRevocation,
    read_freeze_verdict,
)
from hecate.execution.kill_switch import (
    KillSwitchAuthorizationError,
    KillSwitchConflictError,
    KillSwitchService,
    KillSwitchTargetNotFoundError,
)
from hecate.execution.task_control import TaskControlValidationError
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.agent_version import AgentVersionModel
from hecate.models.audit import AuditLogModel
from hecate.models.kill_switch import KillSwitchAuditModel, KillSwitchFreezeModel
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.conftest import DEFAULT_WORKSPACE_ID

ADMIN = uuid.UUID("00000000-0000-0000-0000-00000000a101")
OTHER_ADMIN = uuid.UUID("00000000-0000-0000-0000-00000000a102")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-00000000a200")


async def _seed(db, *, workspace_id=DEFAULT_WORKSPACE_ID, admin=ADMIN, role=WorkspaceRole.ADMIN):
    org_id = workspace_id
    db.add(
        OrganizationModel(id=org_id, name=f"org-{workspace_id.hex[:6]}", slug=f"org-{workspace_id.hex}", owner_id=admin)
    )
    db.add(WorkspaceModel(id=workspace_id, org_id=org_id, name="ws", slug=f"ws-{workspace_id.hex}"))
    db.add(UserModel(id=admin, email=f"{admin.hex}@example.com", hashed_password=admin.hex))
    db.add(WorkspaceMemberModel(user_id=admin, workspace_id=workspace_id, role=role))
    await db.flush()
    agents = []
    for index in range(2):
        agent = AgentModel(workspace_id=workspace_id, name=f"ks-agent-{index}")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="c" * 64
        )
        db.add(version)
        db.add(
            AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=workspace_id,
                organization_id=org_id,
                owner_user_id=admin,
            )
        )
        await db.flush()
        deployment = AgentDeploymentModel(
            agent_id=agent.id,
            agent_version_id=version.id,
            workspace_id=workspace_id,
            backend_type=BackendType.BUILTIN,
            access_mode=AccessMode.IN_PROCESS,
            issuer_domain="hecate",
            capability_snapshot={},
            axes_harness="hecate",
            axes_environment="none",
            axes_tool_execution="hecate_gateway",
            is_default=True,
        )
        db.add(deployment)
        await db.flush()
        agents.append((agent.id, deployment.id))
    await db.commit()
    return agents


def _manage(db) -> KillSwitchService:
    return KillSwitchService(db)


async def _activate(db, scope, operation_id, *, reason="incident", agent_id=None, deployment_id=None, actor=ADMIN):
    return await _manage(db).activate(
        workspace_id=DEFAULT_WORKSPACE_ID,
        actor_id=actor,
        scope=scope,
        reason=reason,
        operation_id=operation_id,
        agent_id=agent_id,
        deployment_id=deployment_id,
    )


# --- K01 / K11: three granularities, persisted, stacked ------------------------


@pytest.mark.parametrize(
    ("scope", "pick", "frozen"),
    [
        ("workspace", None, (True, True)),
        ("agent", ("agent", 0), (True, False)),
        ("deployment", ("deployment", 1), (False, True)),
    ],
)
async def test_three_granularities_persist_across_sessions(db_session, scope, pick, frozen):
    agents = await _seed(db_session)
    kwargs: dict = {}
    if pick is not None:
        kind, index = pick
        kwargs = {f"{kind}_id": agents[index][0 if kind == "agent" else 1]}
    receipt = await _activate(db_session, scope, f"op-{scope}", **kwargs)
    assert receipt.outcome == "activated" and receipt.replayed is False
    assert receipt.freeze["scope"] == scope and receipt.freeze["released_at"] is None

    # A fresh session (a restarted service) reads the same state.
    from tests.conftest import test_session_factory

    async with test_session_factory() as restarted:
        verdicts = [
            await read_freeze_verdict(
                restarted, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent, deployment_id=deployment
            )
            for agent, deployment in agents
        ]
    assert [verdict.frozen for verdict in verdicts] == list(frozen)
    assert next(verdict for verdict in verdicts if verdict.frozen).reason == f"kill_switch_{scope}"
    rows = (await restarted.execute(select(KillSwitchFreezeModel))).scalars().all()
    assert len(rows) == 1 and rows[0].scope.value == scope and rows[0].activation_id == f"op-{scope}"
    # The audit receipt is real and bound to the operation id.
    audits = (await restarted.execute(select(KillSwitchAuditModel))).scalars().all()
    assert [(audit.operation_id, audit.outcome.value, audit.actor_id) for audit in audits] == [
        (f"op-{scope}", "activated", ADMIN)
    ]


async def test_stacked_freezes_any_blocks_and_partial_release_keeps_others(db_session):
    agents = await _seed(db_session)
    agent_id, deployment_id = agents[0]
    await _activate(db_session, "workspace", "op-ws")
    await _activate(db_session, "agent", "op-agent", agent_id=agent_id)
    await _activate(db_session, "deployment", "op-dep", deployment_id=deployment_id)
    verdict = await read_freeze_verdict(
        db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, deployment_id=deployment_id
    )
    assert verdict.frozen and verdict.reason == KILL_SWITCH_WORKSPACE
    assert set(verdict.scopes) == {KILL_SWITCH_WORKSPACE, KILL_SWITCH_AGENT, KILL_SWITCH_DEPLOYMENT}
    # The other agent is still caught by the workspace freeze alone.
    other = await read_freeze_verdict(
        db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agents[1][0], deployment_id=agents[1][1]
    )
    assert other.frozen and other.scopes == (KILL_SWITCH_WORKSPACE,)

    # Release the workspace: the agent and deployment freezes still block.
    released = await _manage(db_session).release(
        workspace_id=DEFAULT_WORKSPACE_ID,
        actor_id=ADMIN,
        scope="workspace",
        reason="contained",
        operation_id="rel-ws",
    )
    assert released.outcome == "released" and released.freeze["released_by"] == str(ADMIN)
    verdict = await read_freeze_verdict(
        db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, deployment_id=deployment_id
    )
    assert verdict.frozen and verdict.reason == KILL_SWITCH_AGENT
    assert set(verdict.scopes) == {KILL_SWITCH_AGENT, KILL_SWITCH_DEPLOYMENT}
    other = await read_freeze_verdict(
        db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agents[1][0], deployment_id=agents[1][1]
    )
    assert not other.frozen

    # Release the agent: only the deployment freeze remains.
    await _manage(db_session).release(
        workspace_id=DEFAULT_WORKSPACE_ID,
        actor_id=ADMIN,
        scope="agent",
        reason="contained",
        operation_id="rel-agent",
        agent_id=agent_id,
    )
    verdict = await read_freeze_verdict(
        db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, deployment_id=deployment_id
    )
    assert verdict.frozen and verdict.reason == KILL_SWITCH_DEPLOYMENT and verdict.scopes == (KILL_SWITCH_DEPLOYMENT,)
    # The same agent's second deployment (none here) — with no deployment id the agent alone is free.
    assert not (
        await read_freeze_verdict(db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, deployment_id=None)
    ).frozen

    # Release the deployment: nothing is frozen; rows keep their history.
    await _manage(db_session).release(
        workspace_id=DEFAULT_WORKSPACE_ID,
        actor_id=ADMIN,
        scope="deployment",
        reason="contained",
        operation_id="rel-dep",
        deployment_id=deployment_id,
    )
    verdict = await read_freeze_verdict(
        db_session, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, deployment_id=deployment_id
    )
    assert not verdict.frozen and verdict.reason is None
    status = await _manage(db_session).status(DEFAULT_WORKSPACE_ID, agent_id=agent_id, deployment_id=deployment_id)
    assert status["frozen"] is False and status["freezes"] == [] and status["unverified"] is False


async def test_reactivation_after_release_counts_and_keeps_history(db_session):
    agents = await _seed(db_session)
    await _activate(db_session, "agent", "op-1", agent_id=agents[0][0], reason="first")
    await _manage(db_session).release(
        workspace_id=DEFAULT_WORKSPACE_ID,
        actor_id=ADMIN,
        scope="agent",
        reason="ok",
        operation_id="rel-1",
        agent_id=agents[0][0],
    )
    receipt = await _activate(db_session, "agent", "op-2", agent_id=agents[0][0], reason="second")
    assert receipt.outcome == "activated" and receipt.freeze["reason"] == "second"
    assert receipt.freeze["activation_count"] == 2 and receipt.freeze["activation_id"] == "op-2"
    assert receipt.freeze["released_at"] is None and receipt.freeze["release_id"] is None
    audits = await _manage(db_session).audit_log(DEFAULT_WORKSPACE_ID)
    assert [item["outcome"] for item in audits["items"]] == ["activated", "released", "activated"]
    assert audits["total"] == 3


# --- K03: idempotent management and real audit ---------------------------------


async def test_management_is_idempotent_per_operation_id(db_session):
    agents = await _seed(db_session)
    first = await _activate(db_session, "agent", "op-same", agent_id=agents[0][0], reason="why")
    replay = await _activate(db_session, "agent", "op-same", agent_id=agents[0][0], reason="why")
    assert replay.replayed is True and replay.outcome == "activated"
    assert replay.performed_at.replace(tzinfo=None) == first.performed_at.replace(tzinfo=None)
    assert replay.operation_id == first.operation_id
    # The same id with a different request conflicts and writes nothing.
    with pytest.raises(KillSwitchConflictError):
        await _activate(db_session, "agent", "op-same", agent_id=agents[0][0], reason="different")
    with pytest.raises(KillSwitchConflictError):
        await _activate(db_session, "agent", "op-same", agent_id=agents[1][0], reason="why")
    # A second activation under a new id is a recorded no-op: the first facts stand.
    noop = await _activate(db_session, "agent", "op-other", agent_id=agents[0][0], reason="again")
    assert noop.outcome == "already_active" and noop.replayed is False
    assert noop.freeze["reason"] == "why" and noop.freeze["activation_id"] == "op-same"
    # Releasing something that is not frozen is a recorded no-op too.
    release = await _manage(db_session).release(
        workspace_id=DEFAULT_WORKSPACE_ID,
        actor_id=ADMIN,
        scope="deployment",
        reason="n/a",
        operation_id="rel-none",
        deployment_id=agents[1][1],
    )
    assert release.outcome == "not_frozen" and release.freeze is None
    audits = (await _manage(db_session).audit_log(DEFAULT_WORKSPACE_ID))["items"]
    assert [(item["operation_id"], item["outcome"]) for item in audits] == [
        ("rel-none", "not_frozen"),
        ("op-other", "already_active"),
        ("op-same", "activated"),
    ]
    # Every audit row carries the actor, the reason and a request digest.
    rows = (await db_session.execute(select(KillSwitchAuditModel))).scalars().all()
    assert all(row.actor_id == ADMIN and len(row.request_digest) == 64 for row in rows)


# --- K02: authorization, tenant ownership, forged scopes ------------------------


async def test_only_persisted_workspace_admins_operate(db_session):
    agents = await _seed(db_session)
    db_session.add(UserModel(id=OTHER_ADMIN, email="other@example.com", hashed_password="x"))
    db_session.add(
        WorkspaceMemberModel(user_id=OTHER_ADMIN, workspace_id=DEFAULT_WORKSPACE_ID, role=WorkspaceRole.EDITOR)
    )
    await db_session.commit()
    for actor in (OTHER_ADMIN, uuid.uuid4(), None):
        with pytest.raises(KillSwitchAuthorizationError):
            await _activate(db_session, "workspace", f"op-{actor}", actor=actor)
    assert not (await db_session.execute(select(KillSwitchFreezeModel))).scalars().all()
    # The rejected attempt left a rejection audit in the caller's workspace.
    rejections = (
        (await db_session.execute(select(AuditLogModel).where(AuditLogModel.action == "KILL_SWITCH_ACTIVATE_REJECTED")))
        .scalars()
        .all()
    )
    assert len(rejections) == 3 and all(not row.success for row in rejections)
    assert agents  # seeded


async def test_cross_tenant_targets_are_indistinguishable_from_missing(db_session):
    await _seed(db_session)
    foreign_agents = await _seed(db_session, workspace_id=OTHER_WS, admin=OTHER_ADMIN)
    assert foreign_agents
    for scope, kwargs in (
        ("agent", {"agent_id": foreign_agents[0][0]}),
        ("deployment", {"deployment_id": foreign_agents[1][1]}),
        ("agent", {"agent_id": uuid.uuid4()}),
        ("deployment", {"deployment_id": uuid.uuid4()}),
    ):
        with pytest.raises(KillSwitchTargetNotFoundError):
            await _activate(db_session, scope, f"op-{scope}-{next(iter(kwargs.values()))}", **kwargs)
    # No freeze landed in either workspace.
    assert not (await db_session.execute(select(KillSwitchFreezeModel))).scalars().all()
    assert not (await read_freeze_verdict(db_session, workspace_id=OTHER_WS, agent_id=None, deployment_id=None)).frozen
    # Reads of a foreign agent/deployment through the status view are 404 too.
    with pytest.raises(KillSwitchTargetNotFoundError):
        await _manage(db_session).status(DEFAULT_WORKSPACE_ID, agent_id=foreign_agents[0][0])
    with pytest.raises(KillSwitchTargetNotFoundError):
        await _manage(db_session).status(DEFAULT_WORKSPACE_ID, deployment_id=foreign_agents[1][1])
    with pytest.raises(KillSwitchTargetNotFoundError):
        await _manage(db_session).status(uuid.uuid4())


@pytest.mark.parametrize(
    ("scope", "kwargs"),
    [
        ("workspace", {"agent_id": uuid.uuid4()}),
        ("workspace", {"deployment_id": uuid.uuid4()}),
        ("agent", {}),
        ("agent", {"agent_id": uuid.uuid4(), "deployment_id": uuid.uuid4()}),
        ("deployment", {}),
        ("deployment", {"agent_id": uuid.uuid4(), "deployment_id": uuid.uuid4()}),
        ("tenant", {}),
    ],
)
async def test_forged_or_mismatched_scopes_are_rejected(db_session, scope, kwargs):
    await _seed(db_session)
    with pytest.raises(TaskControlValidationError):
        await _activate(db_session, scope, f"op-{scope}-{list(kwargs)}", **kwargs)
    assert not (await db_session.execute(select(KillSwitchFreezeModel))).scalars().all()


async def test_blank_reason_and_operation_id_are_rejected(db_session):
    await _seed(db_session)
    with pytest.raises(TaskControlValidationError):
        await _activate(db_session, "workspace", "op-blank", reason="   ")
    with pytest.raises(TaskControlValidationError):
        await _activate(db_session, "workspace", "")
    with pytest.raises(TaskControlValidationError):
        await _activate(db_session, "workspace", "x" * 129)


# --- check_action: the shared contract -----------------------------------------


def _context(**overrides):
    base = PolicyContext(
        principal=None,
        tool_name="biz_tool",
        arguments={"path": "reports/q.txt"},
        arguments_digest="d" * 64,
        workspace_id=str(DEFAULT_WORKSPACE_ID),
    )
    return replace(base, **overrides)


class _AllowProfile(PolicyProfile):
    """A profile that allows everything; only the floor can deny."""

    @property
    def version(self) -> str:
        return "allow-all"

    async def evaluate(self, context: PolicyContext) -> PolicyOutcome:
        return PolicyOutcome(ActionDecision.ALLOW, self.version)


def _now():
    from datetime import UTC, datetime

    return datetime.now(UTC)


async def test_check_action_reports_each_granularity(db_session):
    agents = await _seed(db_session)
    agent_id, deployment_id = agents[0]
    view = PrincipalLifecycleRevocation(db_session, agent_id)
    assert await view.check_action(_context()) is None
    await _activate(db_session, "deployment", "op-dep", deployment_id=deployment_id)
    assert await view.check_action(_context()) is None  # the context carries no deployment: nothing to match
    assert await view.check_action(_context(deployment_id=str(deployment_id))) == KILL_SWITCH_DEPLOYMENT
    await _activate(db_session, "agent", "op-agent", agent_id=agent_id)
    assert await view.check_action(_context()) == KILL_SWITCH_AGENT
    assert await view.check_action(_context(deployment_id=str(deployment_id))) == KILL_SWITCH_AGENT
    await _activate(db_session, "workspace", "op-ws")
    assert await view.check_action(_context()) == KILL_SWITCH_WORKSPACE
    # Another workspace is unaffected.
    assert (
        await PrincipalLifecycleRevocation(db_session, None).check_action(_context(workspace_id=str(OTHER_WS))) is None
    )
    # is_revoked keeps its meaning: a freeze is not a principal revocation.
    assert await PrincipalLifecycleRevocation(db_session, agent_id).is_revoked(_principal(agent_id)) is False


def _principal(agent_id):
    from hecate_governance.principal import ActionPrincipal, PrincipalSource

    return ActionPrincipal(
        actor=f"agent:{agent_id}", source=PrincipalSource.PLATFORM_ENTRY, agent_principal=str(agent_id)
    )


async def test_check_action_principal_revocation_wins_and_identity_comes_from_server(db_session):
    agents = await _seed(db_session)
    agent_id, deployment_id = agents[0]
    principal = _principal(agent_id)
    view = PrincipalLifecycleRevocation(db_session, None)
    assert await view.check_action(_context(principal=principal)) is None
    await _activate(db_session, "agent", "op-agent", agent_id=agent_id)
    # The agent comes from the verified envelope, not from the view's own binding.
    assert await view.check_action(_context(principal=principal)) == KILL_SWITCH_AGENT
    # A deployment resolved through the verified envelope's deployment id.
    principal_dep = principal.model_copy(update={"deployment_id": str(deployment_id)})
    await _activate(db_session, "deployment", "op-dep", deployment_id=deployment_id)
    assert (
        await PrincipalLifecycleRevocation(db_session, agents[1][0]).check_action(_context(principal=principal_dep))
        == KILL_SWITCH_AGENT
    )
    # Revocation of the principal lifecycle is reported first.
    row = (
        await db_session.execute(select(AgentPrincipalModel).where(AgentPrincipalModel.agent_id == agent_id))
    ).scalar_one()
    row.lifecycle = PrincipalLifecycle.REVOKED
    await db_session.commit()
    assert await view.check_action(_context(principal=principal)) == PRINCIPAL_REVOKED


async def test_check_action_resolves_scope_from_the_original_task_binding(db_session):
    agents = await _seed(db_session)
    agent_id, deployment_id = agents[0]
    # A platform task with one run admitted under the agent's deployment.
    from hecate.models.run import RunModel
    from hecate.models.task import TaskModel

    await db_session.execute(
        update(AgentPrincipalModel)
        .where(AgentPrincipalModel.agent_id == agent_id)
        .values(sponsor_bound_at=datetime.now(UTC))
    )
    task = TaskModel(
        goal="g",
        initiator_ref={
            "initiator": str(ADMIN),
            "principal_id": str(agent_id),
            "workload": {
                "deployment": {"kind": "deployment", "issuer_domain": "hecate", "id": str(deployment_id)},
                "workload_id": "w",
            },
            "audience": "a",
        },
        workspace_id=DEFAULT_WORKSPACE_ID,
        issuer_domain="hecate",
    )
    db_session.add(task)
    await db_session.flush()
    db_session.add(
        RunModel(
            task_id=task.id,
            deployment_id=deployment_id,
            attempt_no=1,
            workspace_id=DEFAULT_WORKSPACE_ID,
            issuer_domain="hecate",
            identity_chain=task.initiator_ref,
            backend_ref={"kind": "run", "issuer_domain": "hecate", "id": str(uuid.uuid4())},
        )
    )
    await db_session.commit()
    view = PrincipalLifecycleRevocation(db_session)  # no agent, no workspace bound
    bare = PolicyContext(principal=None, tool_name="t", arguments={}, arguments_digest="x", task_ref=str(task.id))
    assert await view.check_action(bare) is None
    await _activate(db_session, "agent", "op-agent", agent_id=agent_id)
    assert await view.check_action(bare) == KILL_SWITCH_AGENT
    # A task ref that is not a platform task binds nothing.
    assert await view.check_action(replace(bare, task_ref="a-session-id")) is None
    assert await view.check_action(replace(bare, task_ref=None)) is None
    # A context naming another tenant than the task's runs is not trusted as a binding.
    assert await view.check_action(replace(bare, workspace_id=str(OTHER_WS))) == REVOCATION_UNVERIFIED
    assert (
        await view.check_action(
            replace(bare, workspace_id=str(OTHER_WS), deployment_id=str(deployment_id), principal=_principal(agent_id))
        )
        == REVOCATION_UNVERIFIED
    )
    assert (
        await view.check_action(replace(bare, deployment_id=str(agents[1][1]), principal=_principal(agents[1][0])))
        == REVOCATION_UNVERIFIED
    )
    assert (
        await view.check_action(_context(workspace_id=str(OTHER_WS), deployment_id=str(deployment_id)))
        == REVOCATION_UNVERIFIED
    )
    assert await view.check_action(_context(deployment_id=str(uuid.uuid4()))) == REVOCATION_UNVERIFIED

    row = (
        await db_session.execute(select(AgentPrincipalModel).where(AgentPrincipalModel.agent_id == agent_id))
    ).scalar_one()
    row.lifecycle = PrincipalLifecycle.REVOKED
    await db_session.commit()
    assert await view.check_action(bare) == PRINCIPAL_REVOKED


async def test_check_action_fails_closed_when_state_cannot_be_read(db_session):
    agents = await _seed(db_session)
    view = PrincipalLifecycleRevocation(db_session, agents[0][0])

    class _Broken:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("pg://user:secret@host/db is down")

    broken = PrincipalLifecycleRevocation(_Broken(), agents[0][0])
    assert await broken.check_action(_context()) == REVOCATION_UNVERIFIED
    with pytest.raises(KillSwitchStateUnavailableError):
        await read_freeze_verdict(_Broken(), workspace_id=DEFAULT_WORKSPACE_ID, agent_id=None, deployment_id=None)
    # A session-less view has no state source: it defers to the compatible
    # ``is_revoked`` contract (the db-less composition semantics).
    assert await PrincipalLifecycleRevocation(None, None).check_action(_context()) is None
    assert await view.check_action(_context(workspace_id=None)) is None


async def test_approved_action_is_hard_denied_while_frozen(db_session):
    """The actual T3 chain stops a frozen scope before any approval check."""
    agents = await _seed(db_session)
    view = PrincipalLifecycleRevocation(db_session, agents[0][0])
    service = GovernanceService(_AllowProfile(), revocation=view)
    context = _context(principal=_principal(agents[0][0]), invocation_id="inv-1")
    assert (await service.authorize(context, now=_now())).allowed
    await _activate(db_session, "workspace", "op-ws")
    denied = await service.authorize(context, approval_ref="an-approved-binding", now=_now())
    assert not denied.allowed
    assert denied.violation.value == KILL_SWITCH_WORKSPACE and denied.layer.value == "hard_deny"
    await _manage(db_session).release(
        workspace_id=DEFAULT_WORKSPACE_ID, actor_id=ADMIN, scope="workspace", reason="ok", operation_id="rel-ws"
    )
    assert (await service.authorize(context, now=_now())).allowed
