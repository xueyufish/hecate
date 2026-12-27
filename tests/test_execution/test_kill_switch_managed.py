"""Kill switch propagation to managed runners and the deployment registry (M2-T4, K13).

Host channel routes run through the mounted ``/managed`` router with a real
enrolled host; the delivery service and the deployment registry are
exercised directly. The runner-side reaction to the ``kill-switch-frozen``
channel code is covered in the runner package's own suite.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from hecate.contracts.execution.capabilities import CAPABILITY_NAMES, BackendCapabilities, OwnershipAxes
from hecate.execution import managed_channel as channel
from hecate.execution.deployment_registry import DeploymentRegistry, DeploymentRegistryError
from hecate.execution.governance_revocation import KillSwitchStateUnavailableError, read_freeze_verdict
from hecate.execution.kill_switch import KillSwitchService
from hecate.execution.managed_channel import KillSwitchFrozenError, ManagedDeliveryService
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.audit import AuditLogModel
from hecate.models.managed_delivery import ManagedDeliveryModel
from tests.conftest import DEFAULT_WORKSPACE_ID as WS
from tests.conftest import test_session_factory
from tests.test_execution.test_managed_channel import (  # noqa: F401 — shared channel fixtures/helpers
    ADMIN,
    _auth_header,
    _enroll_host,
    _host_credential,
    _seed_workspace,
)
from tests.test_execution.test_managed_channel import (
    auth_context as _auth_context,
)
from tests.test_execution.test_managed_channel import (
    client as _client,
)
from tests.test_execution.test_managed_channel import (
    secrets as _secrets,
)

# The managed channel's own fixtures, re-exported under module-local names.
auth_context = _auth_context
client = _client
secrets = _secrets


async def _seed_agent(db, workspace_id=WS):
    agent = AgentModel(workspace_id=workspace_id, name=f"ks-managed-{uuid.uuid4().hex[:6]}")
    db.add(agent)
    await db.flush()
    version = AgentVersionModel(agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="m" * 64)
    db.add(version)
    db.add(
        AgentPrincipalModel(
            id=agent.id, agent_id=agent.id, workspace_id=workspace_id, organization_id=workspace_id, owner_user_id=ADMIN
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
    await db.commit()
    return agent, deployment


async def _freeze(db, scope, operation_id, **ids):
    return await KillSwitchService(db).activate(
        workspace_id=WS, actor_id=ADMIN, scope=scope, reason="incident", operation_id=operation_id, **ids
    )


async def _release(db, scope, operation_id, **ids):
    return await KillSwitchService(db).release(
        workspace_id=WS, actor_id=ADMIN, scope=scope, reason="contained", operation_id=operation_id, **ids
    )


async def _queue(db, enrollment_id, *, agent_id, deployment_id) -> uuid.UUID:
    row = await ManagedDeliveryService(db).queue_delivery(
        workspace_id=WS,
        enrollment_id=enrollment_id,
        delivery_id=uuid.uuid4(),
        task_ref={"issuer_domain": "hecate", "id": str(uuid.uuid4())},
        run_ref={"issuer_domain": "hecate", "id": str(uuid.uuid4())},
        input_payload={"agent_id": str(agent_id), "deployment_id": str(deployment_id), "messages": []},
    )
    await db.commit()
    return row.id


def _accept_body(delivery_row_id) -> dict:
    return {
        "delivery_row_id": str(delivery_row_id),
        "local_task_ref": {"issuer_domain": "host", "id": "t"},
        "local_run_ref": {"issuer_domain": "host", "id": "r"},
    }


async def test_workspace_freeze_closes_the_host_channel_until_release(  # noqa: F811 — imported fixtures
    client: AsyncClient,
    db_session,
    secrets,  # noqa: F811
):
    """Pull and accept refuse with 403 ``kill-switch-frozen``; no lease is issued."""
    await _seed_workspace(db_session)
    info = await _enroll_host(client, db_session)
    credential = await _host_credential(client)
    headers = _auth_header(credential)
    assert (await client.get("/managed/host/pull?cursor=0", headers=headers)).status_code == 200

    await _freeze(db_session, "workspace", "op-ws")
    pulled = await client.get("/managed/host/pull?cursor=0", headers=headers)
    assert pulled.status_code == 403, pulled.text
    assert pulled.json()["detail"]["error"]["code"] == "kill-switch-frozen"
    assert "kill_switch_workspace" in pulled.json()["detail"]["error"]["message"]
    assert set(pulled.json()) == {"detail"}  # no lease is issued
    # The work-delivery gate precedes the delivery lookup: nothing is accepted.
    accept = await client.post("/managed/host/accept", json=_accept_body(uuid.uuid4()), headers=headers)
    assert accept.status_code == 403 and accept.json()["detail"]["error"]["code"] == "kill-switch-frozen"
    # Queueing a new dispatch intent is refused at the service boundary too.
    async with test_session_factory() as db:
        with pytest.raises(KillSwitchFrozenError):
            await ManagedDeliveryService(db).queue_delivery(
                workspace_id=WS,
                enrollment_id=uuid.UUID(info["enrollment_id"]),
                delivery_id=uuid.uuid4(),
                task_ref={"issuer_domain": "hecate", "id": str(uuid.uuid4())},
                run_ref={"issuer_domain": "hecate", "id": str(uuid.uuid4())},
                input_payload={"messages": []},
            )
    assert not (await db_session.execute(select(ManagedDeliveryModel))).scalars().all()

    await _release(db_session, "workspace", "rel-ws")
    reopened = await client.get("/managed/host/pull?cursor=0", headers=headers)
    assert reopened.status_code == 200 and reopened.json()["lease"]


async def test_deployment_and_agent_freezes_hold_deliveries(  # noqa: F811 — imported fixtures
    client: AsyncClient,
    db_session,
    secrets,  # noqa: F811
):
    """A delivery of a frozen agent/deployment is never handed over or accepted."""
    await _seed_workspace(db_session)
    info = await _enroll_host(client, db_session)
    agent, deployment = await _seed_agent(db_session)
    held = await _queue(db_session, uuid.UUID(info["enrollment_id"]), agent_id=agent.id, deployment_id=deployment.id)
    credential = await _host_credential(client)
    headers = _auth_header(credential)

    await _freeze(db_session, "deployment", "op-dep", deployment_id=deployment.id)
    pulled = await client.get("/managed/host/pull?cursor=0", headers=headers)
    assert pulled.status_code == 200 and pulled.json()["deliveries"] == [] and pulled.json()["lease"]
    refused = await client.post("/managed/host/accept", json=_accept_body(held), headers=headers)
    assert refused.status_code == 403 and refused.json()["detail"]["error"]["code"] == "kill-switch-frozen"
    async with test_session_factory() as db:
        row = await db.get(ManagedDeliveryModel, held)
        assert row.state == "pending" and row.accepted_refs is None

    await _release(db_session, "deployment", "rel-dep", deployment_id=deployment.id)
    await _freeze(db_session, "agent", "op-agent", agent_id=agent.id)
    pulled = await client.get("/managed/host/pull?cursor=0", headers=headers)
    assert pulled.status_code == 200 and pulled.json()["deliveries"] == []
    await _release(db_session, "agent", "rel-agent", agent_id=agent.id)

    delivered = await client.get("/managed/host/pull?cursor=0", headers=headers)
    assert [d["delivery_row_id"] for d in delivered.json()["deliveries"]] == [str(held)]
    accepted = await client.post("/managed/host/accept", json=_accept_body(held), headers=headers)
    assert accepted.status_code == 200 and accepted.json()["state"] == "delivered"
    attempt = {key: value for key, value in _accept_body(held).items() if key != "delivery_row_id"}
    # This delivery has synthetic refs and may upload evidence, but cannot start a Run.
    assert (await client.post("/managed/host/attempts", json=attempt, headers=headers)).status_code == 422
    await _freeze(db_session, "deployment", "op-dep-again", deployment_id=deployment.id)
    blocked_attempt = await client.post("/managed/host/attempts", json=attempt, headers=headers)
    assert blocked_attempt.status_code == 403
    assert blocked_attempt.json()["detail"]["error"]["code"] == "kill-switch-frozen"
    await _release(db_session, "deployment", "rel-dep-again", deployment_id=deployment.id)
    evidence = {**attempt, "starting_execution": False}
    assert (await client.post("/managed/host/attempts", json=evidence, headers=headers)).status_code == 200


async def test_held_delivery_does_not_starve_another_agent(client, db_session, secrets):  # noqa: F811
    """A full page of held deliveries must not prevent unrelated work on this host."""
    await _seed_workspace(db_session)
    enrollment = uuid.UUID((await _enroll_host(client, db_session))["enrollment_id"])
    for _ in range(2):
        agent, deployment = await _seed_agent(db_session)
        await _queue(db_session, enrollment, agent_id=agent.id, deployment_id=deployment.id)
    service = ManagedDeliveryService(db_session)
    first, second = await service.pull_batch(enrollment_id=enrollment)
    await _freeze(db_session, "agent", "hold-first", agent_id=uuid.UUID(first.input_payload["agent_id"]))
    batch = await service.pull_batch(enrollment_id=enrollment, limit=1)
    assert [row.id for row in batch] == [second.id]
    await _release(db_session, "agent", "release-first", agent_id=uuid.UUID(first.input_payload["agent_id"]))
    assert (await service.pull_batch(enrollment_id=enrollment, limit=1))[0].id == first.id


class _Broken:
    async def execute(self, *args, **kwargs):
        raise RuntimeError("pg://user:secret@host/db down")


async def test_work_delivery_gate_fails_closed_when_state_unreadable(db_session):
    host = SimpleNamespace(workspace_id=WS, trust_root_name="")
    with pytest.raises(KillSwitchStateUnavailableError) as unreadable:
        await read_freeze_verdict(_Broken(), workspace_id=WS, agent_id=None, deployment_id=None)
    assert "secret" not in str(unreadable.value)
    with pytest.raises(KillSwitchFrozenError) as refused:
        await channel.assert_host_not_frozen(host, _Broken())
    assert "could not be verified" in str(refused.value)
    with pytest.raises(KillSwitchFrozenError):
        await channel.verify_expected_config(host, _Broken(), reported_fingerprint=None)
        with pytest.raises(KillSwitchFrozenError):
            await ManagedDeliveryService(_Broken()).assert_scope_not_frozen(
                WS, input_payload={"agent_id": str(uuid.uuid4())}
            )


async def test_deployment_registry_refuses_writes_on_frozen_scopes(db_session):
    await _seed_workspace(db_session)
    agent, deployment = await _seed_agent(db_session)
    agent_id, deployment_id = agent.id, deployment.id  # ids survive later rollbacks
    principals = PrincipalRegistry(db_session)
    principal = await principals.get_active_for_agent(agent_id)
    assert principal is not None
    await principals.replace_sponsor(principal.id, workspace_id=WS, sponsor_id=ADMIN, actor_id=ADMIN)
    await db_session.commit()

    registry = DeploymentRegistry(db_session)
    assert await registry.freeze_reason(WS, agent_id=agent_id, deployment_id=deployment_id) is None
    assert await registry.freeze_reason(uuid.uuid4()) is None  # another tenant is unaffected

    axes = OwnershipAxes.from_dict({"harness": "hecate", "environment": "none", "tool_execution": "hecate_gateway"})
    snapshot = BackendCapabilities.from_dict(
        {
            "contract_version": "0.1",
            "backend_type": "builtin",
            "ownership": axes.to_dict(),
            "capabilities": {name: "unsupported" for name in CAPABILITY_NAMES},
        }
    ).to_dict()

    await _freeze(db_session, "agent", "op-agent", agent_id=agent_id)
    assert await registry.freeze_reason(WS, agent_id=agent_id) == "kill_switch_agent"
    with pytest.raises(DeploymentRegistryError, match="kill switch active \\(kill_switch_agent\\)"):
        await registry.register(
            agent_id,
            BackendType.BUILTIN,
            AccessMode.IN_PROCESS,
            axes,
            workspace_id=WS,
            capability_snapshot=snapshot,
            registered_by=ADMIN,
        )
    rejected = (
        (await db_session.execute(select(AuditLogModel).where(AuditLogModel.action == "AGENT_DEPLOYMENT_REJECTED")))
        .scalars()
        .all()
    )
    assert rejected and "kill_switch_agent" in rejected[-1].metadata_["reason"]
    assert rejected[-1].success is False
    await db_session.rollback()

    await _release(db_session, "agent", "rel-agent", agent_id=agent_id)
    second = await registry.register(
        agent.id, BackendType.SELF_HOSTED, AccessMode.REMOTE_SERVICE, axes, workspace_id=WS, registered_by=ADMIN
    )
    second_id = second.id
    await db_session.commit()

    await _freeze(db_session, "deployment", "op-dep", deployment_id=deployment_id)
    assert await registry.freeze_reason(WS, deployment_id=deployment_id) == "kill_switch_deployment"
    with pytest.raises(DeploymentRegistryError, match="kill_switch_deployment"):
        await registry.set_default(agent.id, deployment.id, workspace_id=WS, actor_id=ADMIN)
    await db_session.rollback()
    assert (await registry.get_for_workspace(deployment_id, WS)).is_default is True
    assert (await registry.get_for_workspace(second_id, WS)).is_default is False

    await _release(db_session, "deployment", "rel-dep", deployment_id=deployment_id)
    await registry.set_default(agent_id, second.id, workspace_id=WS, actor_id=ADMIN)
    await db_session.commit()
    assert (await registry.get_for_workspace(second_id, WS)).is_default is True
