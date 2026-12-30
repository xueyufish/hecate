"""Run the managed Skill recovery matrix with an isolated PostgreSQL control plane."""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from hecate.channel.api.managed import router as managed_router
from hecate.core.composition.durable_platform import DurableSuite, set_durable_suite
from hecate.core.deps import get_db
from hecate.core.deps_workspace import get_auth_context
from hecate.execution.managed_credentials import material_digest
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.execution.trust_roots import TrustRootRegistry
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.scenarios import test_runner_managed_skill_gateway as managed_skill
from tests.scenarios.test_runner_managed_skill_gateway import (
    controlled_image as controlled_image,
)
from tests.scenarios.test_runner_managed_skill_gateway import (
    test_signed_managed_runner_executes_frozen_skill_once as test_signed_managed_runner_executes_frozen_skill_once,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    auth_context as auth_context,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    isolated_worker_image as isolated_worker_image,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    runner_constraints as runner_constraints,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    wheel_dist as wheel_dist,
)
from tests.scenarios.tools.managed_platform import ADMIN, ISSUER, ROOT_NAME, SECRET, WS, get_or_none_durable_suite
from tests.test_execution.conftest import harness as harness

pytestmark = managed_skill.pytestmark


@pytest.fixture
async def sc08_stack(harness, auth_context, managed_secrets, monkeypatch):
    """Bind the production managed router and command recorder to the test schema."""
    assert harness["pg"]
    session_factory = harness["session_factory"]
    store = harness["store"]
    async with session_factory() as db:
        assert db.bind.dialect.name == "postgresql"
        db.add(UserModel(id=ADMIN, email="managed-r1-admin@example.test", hashed_password=uuid.uuid4().hex))
        await db.flush()
        db.add(OrganizationModel(id=WS, name="Managed R1", slug=f"r1-{WS.hex[:12]}", owner_id=ADMIN))
        await db.flush()
        db.add(WorkspaceModel(id=WS, org_id=WS, name="Managed R1", slug=f"r1-{WS.hex}"))
        await db.flush()
        db.add(WorkspaceMemberModel(workspace_id=WS, user_id=ADMIN, role=WorkspaceRole.ADMIN))
        await db.commit()

    app = FastAPI()
    app.include_router(managed_router)

    async def get_session():
        async with session_factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def admit():
        async with session_factory() as db:
            await TrustRootRegistry(db).register(
                workspace_id=WS,
                name=ROOT_NAME,
                material_digest=material_digest(SECRET),
                issuer_domain=ISSUER,
                config_fingerprint="cfg-sc05",
            )
            await db.commit()

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_auth_context] = lambda: auth_context
    seed_agent = managed_skill._seed_agent

    async def seed_with_bound_sponsor(db, *args, **kwargs):
        result = await seed_agent(db, *args, **kwargs)
        await PrincipalRegistry(db).replace_sponsor(result[0].id, workspace_id=WS, sponsor_id=ADMIN, actor_id=ADMIN)
        await db.commit()
        return result

    monkeypatch.setattr(managed_skill, "_seed_agent", seed_with_bound_sponsor)
    previous_suite = get_or_none_durable_suite()
    set_durable_suite(DurableSuite(store=store, recorder=store, ledger=store, backend="postgres", ledger_source="core"))
    try:
        yield {"app": app, "admit": admit, "session_factory": session_factory, "platform_store": store}
    finally:
        set_durable_suite(previous_suite)


@pytest.fixture(autouse=True)
async def isolated_runner_databases(monkeypatch):
    """Give each installed Runner new PostgreSQL tables and a read-only ledger connection."""
    base = os.getenv("HECATE_STEP6_POSTGRES_URL")
    ledger = os.getenv("HECATE_TEST_MANAGED_SKILL_LEDGER_DATABASE")
    if not base or not ledger:
        pytest.skip("requires isolated PostgreSQL and a PostgreSQL ledger reader")
    writer_url = make_url(base)
    reader_url = make_url(ledger)
    assert writer_url.get_backend_name() == reader_url.get_backend_name() == "postgresql"
    assert (writer_url.host, writer_url.port, writer_url.database) == (
        reader_url.host,
        reader_url.port,
        reader_url.database,
    )
    assert reader_url.username and writer_url.username != reader_url.username
    engine = create_async_engine(writer_url.set(drivername="postgresql+asyncpg"))
    schema = f"managed_r1_{uuid.uuid4().hex}"
    reader_role = engine.dialect.identifier_preparer.quote_identifier(reader_url.username)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'GRANT USAGE ON SCHEMA "{schema}" TO {reader_role}'))
            await conn.execute(
                text(f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" GRANT SELECT ON TABLES TO {reader_role}')
            )
        for name, url in (
            ("HECATE_TEST_MANAGED_SKILL_HOST_DATABASE", writer_url),
            ("HECATE_TEST_MANAGED_SKILL_LEDGER_DATABASE", reader_url),
        ):
            configured = url.update_query_dict({"options": f"-csearch_path={schema}"})
            monkeypatch.setenv(name, configured.render_as_string(hide_password=False))
        yield
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
