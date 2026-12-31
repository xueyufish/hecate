"""Fresh-database migration baseline gate (PostgreSQL).

Runs the Alembic migration chain from ``001_initial_schema`` against a
throwaway PostgreSQL database and asserts the migrated schema matches BOTH
ORM metadatas — the platform ``Base`` and the durable core's package-owned
``Base`` — with no unexpected leftover tables, the retained key constraints
from the M1-T3 / B keep-list, and an idempotent second ``upgrade head``.

Unit tests build their schema via ``Base.metadata.create_all``, which by
construction cannot observe migration drift — this module is the suite's
guard against the schema/ORM drift bug class (missing tables, missing
columns, broken migration graph) that broke fresh deployments before PR #87.

PostgreSQL is required because the baseline includes hand-written
PostgreSQL-only constructs (partial unique indexes). The test skips when no
local PostgreSQL is reachable and runs in CI via the postgres service
container.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[2]

ADMIN_URL = os.environ.get("DRIFT_ADMIN_URL", "postgresql://hecate:hecate@localhost:5432/postgres")
DRIFT_DB = f"hecate_drift_test_{uuid.uuid4().hex}"
DRIFT_ASYNC_URL = (
    make_url(os.environ.get("DRIFT_DATABASE_URL", ADMIN_URL))
    .set(drivername="postgresql+asyncpg", database=DRIFT_DB)
    .render_as_string(hide_password=False)
)

BOOKKEEPING_TABLES = frozenset({"alembic_version"})

# The retained structures the review matrix depends on (M1-T3 / B keep-list):
# event position uniqueness (platform + durable), the quota reservation
# partial unique index, the Skill version uniqueness binding, and the durable
# budget reservation partial unique index.
KEY_UNIQUE_CONSTRAINTS = {
    ("platform_events", "uq_platform_events_run_position"): (
        "workspace_id",
        "run_issuer_domain",
        "run_ref_id",
        "source_sequence",
    ),
    ("platform_events", "uq_platform_events_unscoped_position"): ("run_issuer_domain", "run_ref_id", "source_sequence"),
    ("quota_reservations", "uq_quota_reservations_open"): ("scope_id", "invocation_key"),
    ("skill_versions", "uq_skill_versions_skill_version"): ("skill_id", "version"),
    ("durable_event_log", "uq_event_stream_position"): ("run_issuer", "run_id", "source", "source_sequence"),
    ("durable_budget_reservations", "uq_durable_budget_open"): ("invocation_key",),
    ("durable_local_approvals", "uq_durable_local_approvals_approval_ref"): ("approval_ref",),
    ("skills", "idx_skills_ws_name_provider"): ("workspace_id", "name", "provider", "deleted", "deleted_at"),
    ("skills", "idx_skills_ws_name_unranked"): ("workspace_id", "name", "deleted", "deleted_at"),
}

DURABLE_TABLES: frozenset[str] = frozenset(
    {
        "durable_accepted_decision",
        "durable_action_intent",
        "durable_action_outcome",
        "durable_budget_reservations",
        "durable_budget_scope",
        "durable_checkpoint",
        "durable_command",
        "durable_event_log",
        "durable_harness_checkpoint",
        "durable_harness_run_record",
        "durable_input_revision",
        "durable_lease",
        "durable_local_approvals",
        "durable_outbox_cursor",
        "durable_outbox_receipt",
        "durable_run_sequence",
        "durable_submission",
        "durable_task_state",
    }
)


def _pg_available() -> bool:
    async def probe() -> bool:
        import asyncpg

        try:
            conn = await asyncio.wait_for(asyncpg.connect(ADMIN_URL), timeout=2)
        except Exception:
            return False
        await conn.close()
        return True

    return asyncio.run(probe())


async def _create_drift_db() -> None:
    import asyncpg

    conn = await asyncpg.connect(ADMIN_URL)
    try:
        await conn.execute(f'CREATE DATABASE "{DRIFT_DB}"')  # noqa: S608 — DDL cannot be parameterized
    finally:
        await conn.close()


async def _drop_drift_db() -> None:
    import asyncpg

    conn = await asyncpg.connect(ADMIN_URL)
    try:
        await conn.execute(f'DROP DATABASE "{DRIFT_DB}"')  # noqa: S608 — DRIFT_DB has an internally generated name
    finally:
        await conn.close()


def _make_config(monkeypatch: pytest.MonkeyPatch) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    monkeypatch.setenv("DATABASE_URL", DRIFT_ASYNC_URL)
    return cfg


class _SchemaSnapshot:
    """Tables with columns, unique index names, and unique constraints."""

    def __init__(
        self,
        tables: dict[str, set[str]],
        uniques: dict[tuple[str, str], tuple[str | None, ...]],
        foreign_keys: set[tuple[str, str, str, str]],
    ):
        self.tables = tables
        self.uniques = uniques
        # (table, column, target table, ondelete) — the restored reference
        # semantics the historical chain enforced by hand.
        self.foreign_keys = foreign_keys


async def _inspect_migrated_schema() -> _SchemaSnapshot:
    from sqlalchemy import inspect
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(DRIFT_ASYNC_URL)
    try:

        def _inspect_sync(conn) -> _SchemaSnapshot:
            inspector = inspect(conn)
            tables = {
                table: {column["name"] for column in inspector.get_columns(table)}
                for table in inspector.get_table_names()
            }
            uniques: dict[tuple[str, str], tuple[str | None, ...]] = {}
            foreign_keys: set[tuple[str, str, str, str]] = set()
            for table in tables:
                for index in inspector.get_indexes(table):
                    if index.get("unique") and (name := index.get("name")):
                        uniques[table, name] = tuple(index["column_names"])
                for constraint in inspector.get_unique_constraints(table):
                    if name := constraint.get("name"):
                        uniques[table, name] = tuple(constraint["column_names"])
                for fk in inspector.get_foreign_keys(table):
                    ondelete = fk.get("options", {}).get("ondelete") or "NO ACTION"
                    for column in fk["constrained_columns"]:
                        foreign_keys.add((table, column, fk["referred_table"], ondelete))
            return _SchemaSnapshot(tables, uniques, foreign_keys)

        async with engine.connect() as conn:
            return await conn.run_sync(_inspect_sync)
    finally:
        await engine.dispose()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_single_head_and_upgrade_twice_is_idempotent(monkeypatch: pytest.MonkeyPatch):
    """One head, a fresh-database upgrade, and a no-op second upgrade."""
    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        heads = ScriptDirectory.from_config(cfg).get_heads()
        expected_head = "011_quota_reservation_open_scope"
        assert heads == [expected_head], f"expected only {expected_head}, got {heads}"

        command.upgrade(cfg, "head")
        # The second run must be a clean no-op: bookkeeping is stable and no
        # DDL re-executes (transactional DDL makes any re-run fail loudly).
        command.upgrade(cfg, "head")
    finally:
        asyncio.run(_drop_drift_db())


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_evaluation_envelope_upgrade_preserves_unverified_history(monkeypatch: pytest.MonkeyPatch):
    """Upgrade a completed historical run without filling unknown authority or validity."""
    import asyncpg

    run_id = uuid.uuid4()

    async def inspect_run(*, seed: bool) -> None:
        connection = await asyncpg.connect(
            make_url(DRIFT_ASYNC_URL).set(drivername="postgresql").render_as_string(hide_password=False)
        )
        try:
            if seed:
                await connection.execute(
                    """
                    INSERT INTO evaluation_runs (id, dataset_id, workspace_id, evaluator_configs, status, completed_at)
                    VALUES ($1, $2, $3, '["exact_match"]', 'completed', now())
                    """,
                    run_id,
                    uuid.uuid4(),
                    uuid.uuid4(),
                )
            else:
                row = await connection.fetchrow(
                    "SELECT status, completed_at, evidence_actor_id, result_envelope "
                    "FROM evaluation_runs WHERE id = $1",
                    run_id,
                )
                assert row is not None
                assert row["status"] == "completed"
                assert row["completed_at"] is not None
                assert row["evidence_actor_id"] is None
                assert row["result_envelope"] is None
        finally:
            await connection.close()

    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        command.upgrade(cfg, "008_scim_restrictions")
        asyncio.run(inspect_run(seed=True))
        command.upgrade(cfg, "head")
        asyncio.run(inspect_run(seed=False))
    finally:
        asyncio.run(_drop_drift_db())


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_baseline_schema_matches_both_metadatas(monkeypatch: pytest.MonkeyPatch):
    """Migrated schema == platform metadata ∪ durable metadata, no leftovers."""
    # Import the app so its production import chain registers every platform
    # model on Base.metadata before the comparison below. (Function-level on
    # purpose: top-level placement trips differing isort verdicts between
    # ruff 0.11 and 0.15.)
    from hecate_durable.storage import Base as DurableBase

    import hecate.main  # noqa: F401
    from hecate.core.database import Base

    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        command.upgrade(cfg, "head")
        snapshot = asyncio.run(_inspect_migrated_schema())
    finally:
        asyncio.run(_drop_drift_db())

    expected: dict[str, set[str]] = {}
    for metadata in (Base.metadata, DurableBase.metadata):
        for table in metadata.sorted_tables:
            expected[table.name] = {column.name for column in table.columns}

    drift: list[str] = []
    migrated_names = set(snapshot.tables)
    for name, columns in expected.items():
        migrated = snapshot.tables.get(name)
        if migrated is None:
            drift.append(f"table '{name}' exists in models but the baseline does not create it")
            continue
        for column in sorted(columns - migrated):
            drift.append(f"column '{name}.{column}' exists in models but the baseline does not create it")
        for column in sorted(migrated - columns):
            drift.append(f"column '{name}.{column}' exists in the baseline but is absent from the models")

    leftovers = sorted(migrated_names - set(expected) - BOOKKEEPING_TABLES)
    if leftovers:
        drift.append(f"unexpected tables left in the schema: {leftovers}")

    # Retired-feature tables (graph workflows, evolution loop, prompt
    # optimization, dataset synthesis, fine tuning) must not linger.
    retired = sorted(
        name
        for name in migrated_names
        if name
        in {
            "workflows",
            "workflow_versions",
            "workflow_runs",
            "evolution_learning_inputs",
            "evolution_runs",
            "skill_candidates",
            "evolution_golden_subsets",
            "prompt_optimization_runs",
            "prompt_optimization_candidates",
            "dataset_synthesis_jobs",
            "fine_tuning_jobs",
        }
    )
    if retired:
        drift.append(f"retired tables came back: {retired}")

    for (table, constraint), columns in KEY_UNIQUE_CONSTRAINTS.items():
        actual = snapshot.uniques.get((table, constraint))
        if actual != columns:
            drift.append(f"unique '{table}.{constraint}' expected on {columns}, found {actual}")

    missing_durable = sorted(DURABLE_TABLES - migrated_names)
    if missing_durable:
        drift.append(f"durable tables missing from the migrated schema: {missing_durable}")

    assert not drift, (
        "Schema/ORM drift detected (the baseline must stay in lockstep with both metadatas):\n" + "\n".join(drift)
    )


# Reference semantics the historical chain enforced by hand and the M1-T3 / C
# baseline restores at the model level: (table, column, target, ondelete).
# The cascade groups govern agent deletion; the plain workspace keys are the
# tenant integrity guards.
RESTORED_FOREIGN_KEYS: tuple[tuple[str, str, str, str], ...] = (
    ("agents", "workspace_id", "workspaces", "NO ACTION"),
    ("agent_policy_configs", "agent_id", "agents", "CASCADE"),
    ("agent_policy_configs", "workspace_id", "workspaces", "CASCADE"),
    ("hook_configs", "agent_id", "agents", "CASCADE"),
    ("hook_configs", "workspace_id", "workspaces", "CASCADE"),
    ("tool_policy_rules", "agent_id", "agents", "CASCADE"),
    ("tool_policy_rules", "workspace_id", "workspaces", "CASCADE"),
    ("budget_snapshots", "workspace_id", "workspaces", "NO ACTION"),
    ("conversations", "workspace_id", "workspaces", "NO ACTION"),
    ("documents", "workspace_id", "workspaces", "NO ACTION"),
    ("evidences", "workspace_id", "workspaces", "NO ACTION"),
    ("messages", "workspace_id", "workspaces", "NO ACTION"),
    ("prompt_versions", "workspace_id", "workspaces", "NO ACTION"),
    ("quota_reservations", "settled_usage_id", "quota_usage", "NO ACTION"),
    ("sessions", "workspace_id", "workspaces", "NO ACTION"),
    ("skills", "workspace_id", "workspaces", "NO ACTION"),
    ("tools", "workspace_id", "workspaces", "NO ACTION"),
)

# Partial unique indexes whose predicate is part of the contract (the B
# keep-list): the predicate decides which rows compete for uniqueness.
PARTIAL_INDEX_PREDICATES = {
    "uq_quota_reservations_open": "released = false AND settled = false",
    "uq_durable_budget_open": "released = false AND settled = false",
    "uq_platform_events_unscoped_position": "workspace_id IS NULL",
    "idx_skills_ws_name_unranked": "provider IS NULL",
}


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_baseline_restores_reference_semantics_and_seed_data(monkeypatch: pytest.MonkeyPatch):
    """Foreign keys, partial-index predicates, and reference seed rows.

    The historical chain enforced tenant integrity and cascade deletion by
    hand and shipped reference rows (default organization/workspace, stock
    model pricings, the Standard Escalation policy). The baseline must keep
    those semantics — the drift gate makes each one explicit.
    """
    import asyncpg

    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        command.upgrade(cfg, "head")

        async def _collect() -> tuple[set[tuple[str, str, str, str]], dict[str, str], dict[str, int]]:
            conn = await asyncpg.connect(DRIFT_ASYNC_URL.replace("+asyncpg://", "://"))
            try:
                fk_rows = await conn.fetch(
                    "SELECT tc.table_name, kcu.column_name, ccu.table_name AS target, "
                    "rc.delete_rule FROM information_schema.table_constraints tc "
                    "JOIN information_schema.key_column_usage kcu "
                    "ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
                    "JOIN information_schema.constraint_column_usage ccu "
                    "ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema "
                    "JOIN information_schema.referential_constraints rc "
                    "ON tc.constraint_name = rc.constraint_name AND tc.constraint_schema = rc.constraint_schema "
                    "WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'public'"
                )
                foreign_keys = {
                    (row["table_name"], row["column_name"], row["target"], row["delete_rule"]) for row in fk_rows
                }
                predicates: dict[str, str] = {}
                for name in PARTIAL_INDEX_PREDICATES:
                    predicate = await conn.fetchval(
                        "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_class c "
                        "JOIN pg_index i ON i.indexrelid = c.oid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE c.relname = $1 AND n.nspname = 'public'",
                        name,
                    )
                    predicates[name] = predicate or ""
                counts: dict[str, int] = {}
                for table in ("organizations", "workspaces", "model_pricings", "escalation_policies"):
                    counts[table] = await conn.fetchval(f"SELECT count(*) FROM {table}")  # noqa: S608 — fixed table names
                return foreign_keys, predicates, counts
            finally:
                await conn.close()

        foreign_keys, predicates, counts = asyncio.run(_collect())
    finally:
        asyncio.run(_drop_drift_db())

    drift: list[str] = []
    for table, column, target, ondelete in RESTORED_FOREIGN_KEYS:
        if (table, column, target, ondelete) not in foreign_keys:
            found = sorted(fk for fk in foreign_keys if fk[0] == table and fk[1] == column)
            drift.append(f"foreign key {table}.{column} -> {target} ({ondelete}) missing; found: {found}")

    for index_name, expected in PARTIAL_INDEX_PREDICATES.items():
        actual = predicates[index_name].replace("(", "").replace(")", "")
        if actual != expected:
            drift.append(f"index '{index_name}' predicate drift: expected {expected!r}, found {actual!r}")

    expected_seed_counts = {
        "organizations": 1,
        "workspaces": 1,
        "model_pricings": 8,
        "escalation_policies": 1,
    }
    for table, expected_count in expected_seed_counts.items():
        actual = counts.get(table)
        if actual != expected_count:
            drift.append(f"seed data drift: {table} has {actual} rows, expected {expected_count}")

    assert not drift, "Reference semantics drift detected:\n" + "\n".join(drift)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_scim_evidence_upgrades_legacy_rows_and_preserves_existing_restrictions(monkeypatch):
    """Upgrade historical data across both revisions, then claim through the real API."""
    from datetime import UTC, datetime, timedelta

    import httpx
    from fastapi import FastAPI
    from hecate_enterprise.scim.users import router
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from hecate.core.auth_context import AuthContext
    from hecate.core.config import settings
    from hecate.core.database import get_db
    from hecate.core.deps_workspace import get_auth_context
    from hecate.models.organization import OrganizationModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

    candidate, restricted, verified, administrator, org, workspace = [uuid.uuid4() for _ in range(6)]
    disabled_at = datetime.now(UTC) - timedelta(days=1)
    expires_at = datetime.now(UTC) + timedelta(minutes=5)

    async def execute_sql(statement, **parameters):
        engine = create_async_engine(DRIFT_ASYNC_URL)
        try:
            async with engine.begin() as connection:
                return await connection.execute(text(statement), parameters)
        finally:
            await engine.dispose()

    async def claim_and_disable():
        engine = create_async_engine(DRIFT_ASYNC_URL)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as db:
                old = await db.get(UserModel, candidate)
                assert (old.sso_id, old.external_id, old.scim_organization_id) == ("legacy-dir", "subject", None)
                blocked = await db.get(UserModel, restricted)
                assert (blocked.active, blocked.scim_disabled_at, blocked.scim_valid_until) == (
                    False,
                    disabled_at,
                    None,
                )
                assert blocked.local_restricted and blocked.local_disabled_at is None
                assert blocked.scim_last_restriction_at == disabled_at
                prior = await db.get(UserModel, verified)
                assert (prior.active, prior.scim_valid_until, prior.scim_subject) == (
                    True,
                    expires_at,
                    "verified-bound-subject",
                )
                assert (prior.scim_organization_id, prior.scim_source_version, prior.scim_source_effective_at) == (
                    org,
                    4,
                    disabled_at,
                )
                assert not prior.local_restricted
                db.add(UserModel(id=administrator, email="operator@example.com", hashed_password="test-only"))
                await db.flush()
                db.add(OrganizationModel(id=org, name="Directory", slug="directory", owner_id=administrator))
                await db.flush()
                db.add(WorkspaceModel(id=workspace, org_id=org, name="Directory", slug="directory"))
                await db.flush()
                db.add_all(
                    [
                        WorkspaceMemberModel(user_id=uid, workspace_id=workspace, role=WorkspaceRole.ADMIN)
                        for uid in (administrator, candidate)
                    ]
                )

            async def test_db():
                async with factory.begin() as db:
                    yield db

            app = FastAPI()
            app.include_router(router)
            app.dependency_overrides[get_db] = test_db
            app.dependency_overrides[get_auth_context] = lambda: AuthContext(
                administrator,
                org,
                workspace,
                WorkspaceRole.ADMIN,
                "jwt",
                None,
            )
            monkeypatch.setattr(settings, "SCIM_ENABLED", True)
            monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", org)
            monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "upgrade-test")
            monkeypatch.setattr(settings, "SCIM_LEGACY_BINDINGS", {candidate: "subject"})
            endpoint = f"/scim/v2/Users/{candidate}"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                claim = await client.post(f"{endpoint}/legacy-enrollment", json={"confirm": True})
                assert claim.json() == {"state": "enrolled"}
                response = await client.patch(
                    endpoint,
                    json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
                    headers={"Authorization": "Bearer upgrade-test"},
                )
                assert response.status_code == 200 and not response.json()["active"]
            async with factory() as db:
                old = await db.get(UserModel, candidate)
                assert (old.scim_organization_id, old.scim_subject, old.active) == (org, "subject", False)
                assert old.scim_disabled_at is not None
        finally:
            await engine.dispose()

    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        command.upgrade(cfg, "005_kill_switch")
        asyncio.run(
            execute_sql(
                "INSERT INTO users (id, email, hashed_password, sso_id, external_id, active) "
                "VALUES (:id, 'legacy@example.com', 'test-only', 'legacy-dir', 'subject', true)",
                id=candidate,
            )
        )
        command.upgrade(cfg, "006_principal_authority")
        asyncio.run(
            execute_sql(
                "INSERT INTO users (id, email, hashed_password, external_id, active, "
                "scim_organization_id, scim_disabled_at) "
                "VALUES (:id, 'restricted@example.com', 'test-only', 'subject', false, :org, :disabled_at)",
                id=restricted,
                org=org,
                disabled_at=disabled_at,
            )
        )
        asyncio.run(
            execute_sql(
                "INSERT INTO users (id, email, hashed_password, external_id, active, "
                "scim_organization_id, scim_valid_until) "
                "VALUES (:id, 'verified@example.com', 'test-only', 'subject', true, :org, :expires_at)",
                id=verified,
                org=org,
                expires_at=expires_at,
            )
        )
        command.upgrade(cfg, "007_scim_evidence")
        asyncio.run(
            execute_sql(
                "UPDATE users SET scim_subject = 'verified-bound-subject', scim_source_version = 4, "
                "scim_source_effective_at = :effective WHERE id = :id",
                effective=disabled_at,
                id=verified,
            )
        )
        command.upgrade(cfg, "head")
        snapshot = asyncio.run(_inspect_migrated_schema())
        assert snapshot.uniques["users", "uq_users_scim_subject"] == ("scim_organization_id", "scim_subject")
        # Conflicting historic external IDs remain unmapped. Use a disambiguated
        # mapping before claiming the historical candidate.
        asyncio.run(execute_sql("UPDATE users SET external_id = 'other-subject' WHERE id <> :id", id=candidate))
        asyncio.run(claim_and_disable())
    finally:
        asyncio.run(_drop_drift_db())


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_quota_settlement_target_upgrade_preserves_legacy_facts(monkeypatch: pytest.MonkeyPatch):
    """Upgrade a populated 009 database without inventing attribution, then exercise rollback."""
    import asyncpg

    workspace, quota_id, usage_id, reservation_id = [uuid.uuid4() for _ in range(4)]

    async def seed() -> None:
        db = await asyncpg.connect(DRIFT_ASYNC_URL.replace("+asyncpg://", "://"))
        try:
            await db.execute(
                "INSERT INTO quota_usage "
                "(id, quota_id, workspace_id, period_start, period_end, used_value, last_updated) "
                "VALUES ($1, $2, $3, now(), now() + interval '1 day', 4, now())",
                usage_id,
                quota_id,
                workspace,
            )
            await db.execute(
                "INSERT INTO quota_reservations (id, invocation_key, resource_type, scope, scope_id, window_type, "
                "units, released, settled, unknown_hold, settled_units, usage_status, detail) "
                "VALUES ($1, 'legacy-settlement', 'cost', 'workspace', $2, 'monthly', 5, false, true, false, 4, "
                "'estimated', 'retained')",
                reservation_id,
                workspace,
            )

        finally:
            await db.close()

    async def verify(*, migrated: bool) -> None:
        db = await asyncpg.connect(DRIFT_ASYNC_URL.replace("+asyncpg://", "://"))
        try:
            row = await db.fetchrow(
                "SELECT settled_units, usage_status, detail FROM quota_reservations WHERE id = $1",
                reservation_id,
            )
            assert tuple(row) == (4, "estimated", "retained")
            assert await db.fetchval("SELECT used_value FROM quota_usage WHERE id = $1", usage_id) == 4
            if migrated:
                target = await db.fetchrow(
                    "SELECT settled_usage_id, settlement_target FROM quota_reservations WHERE id = $1",
                    reservation_id,
                )
                assert tuple(target) == (None, None)
        finally:
            await db.close()

    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        command.upgrade(cfg, "009_evaluation_envelope")
        asyncio.run(seed())
        command.upgrade(cfg, "head")
        asyncio.run(verify(migrated=True))
        command.downgrade(cfg, "009_evaluation_envelope")
        asyncio.run(verify(migrated=False))
        command.upgrade(cfg, "head")
        asyncio.run(verify(migrated=True))
    finally:
        asyncio.run(_drop_drift_db())


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable; set DRIFT_ADMIN_URL or start docker compose")
def test_open_reservation_scope_upgrade_shares_keys_across_tenants_only(monkeypatch: pytest.MonkeyPatch):
    """011 lets two tenants hold one invocation key while keeping a tenant's own key unique.

    Seeds a 010 database where a global index forbids the second tenant's open
    row, upgrades, proves the tenant-scoped rule in both directions, and
    proves the downgrade refuses to recreate the global index over rows that
    would violate it.
    """
    import asyncpg

    tenants = [uuid.uuid4() for _ in range(2)]
    key = "shared-open-key"

    async def insert_reservation(*, tenant: int, released: bool, window: str = "monthly", expect: str) -> None:
        db = await asyncpg.connect(DRIFT_ASYNC_URL.replace("+asyncpg://", "://"))
        try:
            statement = (
                "INSERT INTO quota_reservations (id, invocation_key, resource_type, scope, scope_id, window_type, "
                "units, released, settled, unknown_hold) "
                "VALUES ($1, $2, 'cost', 'workspace', $3, $4, 5, $5, false, false)"
            )
            if expect == "ok":
                await db.execute(statement, uuid.uuid4(), key, tenants[tenant], window, released)
                return
            with pytest.raises(asyncpg.UniqueViolationError):
                await db.execute(statement, uuid.uuid4(), key, tenants[tenant], window, released)
        finally:
            await db.close()

    async def release_tenant_reservations(tenant) -> None:
        db = await asyncpg.connect(DRIFT_ASYNC_URL.replace("+asyncpg://", "://"))
        try:
            await db.execute(
                "UPDATE quota_reservations SET released = true WHERE scope_id = $1 AND invocation_key = $2 "
                "AND released = false",
                tenant,
                key,
            )
        finally:
            await db.close()

    scoped = ("scope_id", "invocation_key")
    asyncio.run(_create_drift_db())
    cfg = _make_config(monkeypatch)
    try:
        command.upgrade(cfg, "010_quota_settlement_target")
        asyncio.run(insert_reservation(tenant=0, released=False, expect="ok"))
        asyncio.run(insert_reservation(tenant=1, released=True, expect="ok"))
        asyncio.run(insert_reservation(tenant=1, released=False, expect="unique"))

        command.upgrade(cfg, "head")
        snapshot = asyncio.run(_inspect_migrated_schema())
        assert snapshot.uniques["quota_reservations", "uq_quota_reservations_open"] == scoped
        asyncio.run(insert_reservation(tenant=1, released=False, expect="ok"))
        asyncio.run(insert_reservation(tenant=0, released=False, expect="unique"))
        asyncio.run(insert_reservation(tenant=0, released=False, window="daily", expect="unique"))

        with pytest.raises(RuntimeError, match="several tenants"):
            command.downgrade(cfg, "010_quota_settlement_target")
        snapshot = asyncio.run(_inspect_migrated_schema())
        assert snapshot.uniques["quota_reservations", "uq_quota_reservations_open"] == scoped

        asyncio.run(release_tenant_reservations(tenants[1]))
        command.downgrade(cfg, "010_quota_settlement_target")
        snapshot = asyncio.run(_inspect_migrated_schema())
        assert snapshot.uniques["quota_reservations", "uq_quota_reservations_open"] == ("invocation_key",)
        command.upgrade(cfg, "head")
        asyncio.run(insert_reservation(tenant=1, released=False, expect="ok"))
    finally:
        asyncio.run(_drop_drift_db())
