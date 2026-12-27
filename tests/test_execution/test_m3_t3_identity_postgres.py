"""Run M3-T3 concurrency and visibility tests on an isolated migrated PostgreSQL database."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.execution.deployment_registry import DeploymentRegistry, DeploymentRegistryError
from hecate.execution.principal_registry import PrincipalRegistry, PrincipalValidationError, VerifiedWorkloadBinding
from hecate.execution.principal_status import AuthorityState, read_principal_authority
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution.test_deployment_registries import BUILTIN_AXES, _version

pytestmark = pytest.mark.timeout(40)


@pytest.fixture
async def pg_identity():
    """Use a dedicated loopback PostgreSQL database migrated by the integration harness."""
    dsn = os.environ.get("HECATE_M3_T3_POSTGRES_URL")
    if not dsn:
        pytest.skip("HECATE_M3_T3_POSTGRES_URL requires an isolated migrated PostgreSQL database")
    url = make_url(dsn)
    assert url.host in {"127.0.0.1", "::1"} and url.database.startswith("hecate_m3_t3_")
    engine = create_async_engine(url, isolation_level="READ COMMITTED")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    key = uuid4().hex
    org, ws, sponsor = uuid4(), uuid4(), uuid4()
    agents = (uuid4(), uuid4())
    try:
        async with factory.begin() as db:
            db.add_all(
                [
                    OrganizationModel(id=org, name="Integration", slug=key, owner_id=sponsor),
                    WorkspaceModel(id=ws, org_id=org, name="Integration", slug=key),
                    UserModel(id=sponsor, email=f"{key}@example.com", hashed_password=key),
                    WorkspaceMemberModel(user_id=sponsor, workspace_id=ws, role=WorkspaceRole.ADMIN),
                ]
            )
            await db.flush()
            for agent_id in agents:
                agent = AgentModel(id=agent_id, workspace_id=ws, name="Integration agent")
                db.add(agent)
                await db.flush()
                await _version(db, agent)
        yield factory, org, ws, sponsor, agents
    finally:
        await engine.dispose()


async def test_postgres_index_serializes_competing_workload_bindings(pg_identity):
    factory, org, ws, sponsor, agents = pg_identity
    subject = uuid4().hex
    release = asyncio.Event()
    arrived = asyncio.Queue()

    async def register(agent_id):
        async with factory.begin() as db:
            await db.scalar(text("SELECT pg_backend_pid()"))
            await arrived.put(agent_id)
            await release.wait()
            evidence = VerifiedWorkloadBinding(
                "https://idp.example", subject, org, ws, agent_id, datetime.now(UTC) + timedelta(minutes=1)
            )
            try:
                return (
                    await PrincipalRegistry(db).register(
                        agent_id, org, sponsor, registered_by=sponsor, workload=evidence
                    )
                ).id
            except PrincipalValidationError as error:
                assert str(error) == "principal or workload is already bound"
                return None

    async with asyncio.TaskGroup() as group:
        first = group.create_task(register(agents[0]))
        second = group.create_task(register(agents[1]))
        await arrived.get()
        await arrived.get()
        release.set()
    assert sum(result is not None for result in (first.result(), second.result())) == 1
    async with factory() as db:
        rows = (await db.scalars(select(AgentPrincipalModel).where(AgentPrincipalModel.idp_subject == subject))).all()
    assert len(rows) == 1


async def test_postgres_revalidation_observes_committed_revocation_and_blocks_activation(pg_identity):
    factory, org, ws, sponsor, (agent, _) = pg_identity
    async with factory.begin() as db:
        principal = await PrincipalRegistry(db).register(agent, org, sponsor, registered_by=sponsor)
        principal_id = principal.id

    args = {"workspace_id": ws, "agent_id": agent, "principal_id": principal_id, "initiator_user_id": sponsor}
    async with factory() as reader, factory() as writer:
        cached_sponsor = await reader.get(UserModel, sponsor)
        assert cached_sponsor.active
        assert (await read_principal_authority(reader, **args)).sponsor_state is AuthorityState.ACTIVE

        await writer.execute(update(UserModel).where(UserModel.id == sponsor).values(active=False))
        activation_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

        async def activate():
            async with factory.begin() as db:
                activation_pid.set_result(await db.scalar(text("SELECT pg_backend_pid()")))
                with pytest.raises(DeploymentRegistryError, match="sponsor_inactive"):
                    await DeploymentRegistry(db).register(
                        agent,
                        BackendType.BUILTIN,
                        AccessMode.IN_PROCESS,
                        BUILTIN_AXES,
                        workspace_id=ws,
                        is_default=True,
                    )

        async with asyncio.TaskGroup() as group:
            group.create_task(activate())
            target_pid = await activation_pid
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            assert len({target_pid, writer_pid, await reader.scalar(text("SELECT pg_backend_pid()"))}) == 3
            async with asyncio.timeout(8):
                while writer_pid not in await reader.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": target_pid}):
                    await asyncio.sleep(0.02)
            await writer.commit()

        fresh = await read_principal_authority(reader, **args)
        assert fresh.sponsor_state is AuthorityState.SUSPENDED
        assert cached_sponsor.active
        assert (
            await reader.scalar(select(AgentDeploymentModel.id).where(AgentDeploymentModel.agent_id == agent)) is None
        )


async def test_postgres_scim_confirmation_racing_disable_cannot_restore_authority(pg_identity, monkeypatch):
    """A delayed trusted positive response cannot outlive a committed restrictive event."""
    import httpx
    from fastapi import FastAPI
    from hecate_enterprise.scim.authority import DirectoryProof
    from hecate_enterprise.scim.users import router

    from hecate.core.config import settings
    from hecate.core.database import get_db
    from hecate.models.audit import AuditLogModel

    factory, org, workspace, sponsor, (agent, _) = pg_identity
    async with factory.begin() as db:
        principal = await PrincipalRegistry(db).register(agent, org, sponsor, registered_by=sponsor)
        principal_id = principal.id
        user = await db.get(UserModel, sponsor)
        user.scim_organization_id = org
        user.scim_subject = "concurrency-subject"
        user.scim_valid_until = datetime.now(UTC) + timedelta(minutes=2)

    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", org)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "pg-scim-test")
    read_proof = asyncio.Event()
    return_proof = asyncio.Event()

    async def delayed_lookup(organization_id, subject):
        proof = DirectoryProof(
            organization_id=organization_id,
            subject=subject,
            version=7,
            active=True,
            effective_at=datetime.now(UTC),
            valid_until=datetime.now(UTC) + timedelta(minutes=5),
        )
        read_proof.set()
        await return_proof.wait()
        return proof

    monkeypatch.setattr("hecate_enterprise.scim.authority._lookup_proof", delayed_lookup)

    async def test_db():
        async with factory.begin() as db:
            yield db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = test_db
    endpoint = f"/scim/v2/Users/{sponsor}"
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer pg-scim-test"},
        ) as client,
        asyncio.TaskGroup() as group,
    ):
        confirmation = group.create_task(client.post(f"{endpoint}/authority-confirmation"))
        await asyncio.wait_for(read_proof.wait(), timeout=5)
        try:
            disabled = await client.patch(
                endpoint, json={"Operations": [{"op": "replace", "path": "active", "value": False}]}
            )
            assert disabled.status_code == 200
            async with factory() as db:
                facts = await read_principal_authority(
                    db, workspace_id=workspace, agent_id=agent, principal_id=principal_id, initiator_user_id=None
                )
                assert facts.sponsor_state is AuthorityState.SUSPENDED
        finally:
            return_proof.set()
        assert (await confirmation).json() == {"decision": "precedes_restriction"}

    async with factory() as db:
        row = await db.get(UserModel, sponsor)
        assert not row.active and row.scim_valid_until is None and row.scim_source_version is None
        audit = await db.scalar(
            select(AuditLogModel).where(
                AuditLogModel.resource_id == sponsor,
                AuditLogModel.action == "SCIM_DIRECTORY_CONFIRMATION",
            )
        )
        assert audit.metadata_["version"] == 7 and audit.metadata_["decision"] == "precedes_restriction"
