# Migrations

Hecate ships a **single PostgreSQL migration baseline**: `alembic/versions/001_initial_schema.py`
creates the full retained platform schema **and** the durable-execution core's
tables with explicit Alembic DDL. The historical incremental chain (the
pre-baseline graph/evolution/prompt-optimization era) was removed together with
the retired ORM models in the same change (M1-T3 / C).

## The baseline model

- One root revision, one head: `001_initial_schema.py`. `alembic heads` must
  always report exactly one head.
- `alembic/env.py` registers **two** metadatas: the platform
  `hecate.core.database.Base.metadata` and the durable core's
  `hecate_durable.storage.Base.metadata`. Both schemas are created by the same
  upgrade and are what the drift gate compares against
  (`tests/test_migrations/test_upgrade_drift.py`).
- A fresh (empty) database must succeed at `alembic upgrade head` **twice in a
  row** — the second run is a no-op, which proves the bookkeeping table is
  stable.
- The upgrade also restores the historical **reference seed data** and
  reference integrity: the default organization + workspace (the zero-UUID
  tenant default), the stock model pricings for cost estimation, the
  "Standard Escalation" alerting policy, the `messages` table, and the
  workspace/agent foreign keys (including the cascade groups on
  `agent_policy_configs` / `hook_configs` / `tool_policy_rules`). The drift
  gate asserts all of them.
- Future schema changes continue as normal Alembic revisions on top of the
  baseline, following the [Expand-Contract Migration Guide](expand-contract-guide.md)
  (add in an expand revision, backfill, switch reads/writes, drop in a contract
  revision).

## Production entry points are PostgreSQL-only

The application engine (`hecate.core.database.create_engine_from_url`) refuses
SQLite and MySQL URLs before any engine is created, with an actionable error.
The durable seam's PostgreSQL binding requires the `psycopg` (v3) driver and
the platform's async engine requires `asyncpg` — both are part of the standard
deployment (`asyncpg` is a base dependency; `psycopg[binary]` ships in the
`scheduling` / `postgres` / `redis` extras, all of which the Docker image
installs).

Development/test paths that legitimately need SQLite (the Runner's development
`durable.database_url` profile, the in-memory unit-test base) are explicit,
separate constructions and are not affected by the production gate.

## Existing development databases: how to switch

Databases created by the pre-baseline chain record an old revision (e.g.
`z4f5a6b7c8d9` or any earlier id). Alembic has **no path** from those
revisions to the new baseline — the chain they point into no longer exists.
Attempted `upgrade head` on such a database fails with an unknown revision
error; this is expected, not corruption.

Pick one of the two supported cutovers:

1. **Recreate (recommended for dev databases).** Take a backup point if the
   data matters (a workspace backup via the Ops API, or `pg_dump`), drop the
   database, recreate it empty, then run `alembic upgrade head` to build the
   new baseline schema. Retired-feature rows (graph workflows, evolution /
   prompt-optimization runs, dataset-synthesis and fine-tuning jobs) have no
   home in the new schema. Recreating a database clears all its data. Verify
   a restore or export plan for retained data before dropping the old database.
2. **Use a separate database.** If the existing database must stay available,
   take a backup, create an empty database under a new name and point
   `DATABASE_URL` at it. Run `alembic upgrade head` and verify the new
   installation before switching the platform and Worker to the new URL.
   Stamping a revision only changes Alembic bookkeeping and would leave the
   empty database without the application tables.

Keep an old-version instance available to restore a pre-baseline full dump.
If you need to carry retained rows into a fresh baseline, export and import
them explicitly. The new schema follows the ORM for timestamp time zones,
JSONB fields and required values. Normalize old timestamps and fill legacy
NULLs for newly required fields before importing. Some defaults are supplied
by the application, so explicit SQL imports should supply those values.

Check where a database stands before deciding:

```bash
alembic current        # prints the recorded revision or (empty for a fresh DB)
alembic heads          # must print exactly one head: 001_initial_schema
```

## Drift gate and CI

`tests/test_migrations/test_upgrade_drift.py` runs the full baseline against a
throwaway PostgreSQL database with a generated name. Set `DRIFT_ADMIN_URL` to
an admin connection on the test instance. Set `DRIFT_DATABASE_URL` if the
migration needs different connection parameters for that same instance. The
gate asserts:

- every table/column of **both** metadatas exists in the migrated schema;
- no unexpected leftover tables exist;
- the key retained constraints exist (Skill version package binding, approval
  one-time consumption, platform/durable event position uniqueness, quota
  reservation partial unique index, and the durable lease/ledger structures);
- a second `upgrade head` on the same database is a clean no-op.

CI's `migrations` job runs the drift gate plus the durable-core fault suite
against real PostgreSQL; when those env vars are missing locally the suites
report explicit skips (a skip is never counted as a pass).

## Version-specific guides

- **[Migrating from 0.1.x (Alpha) to 0.2.x (Beta)](v0.1-to-v0.2.md)** —
  historical guide for the pre-baseline era; retained for archaeology only —
  the 0.2.x migration path it describes was replaced by the single baseline.

## Pattern and historical guides

- **[Migrating from AgentStateStore to SessionStateStore](agent-state-store.md)** —
  breaking change introduced in 13.4a-6 (Aug 2026). Covers what changed, how to
  migrate existing data, and how to verify the migration.
- **[Expand-Contract Migration Guide](expand-contract-guide.md)** — the pattern
  Hecate uses for all post-baseline schema changes: add the new column
  (expand), backfill data, switch reads/writes, drop the old column (contract).
  Required reading before writing Alembic migrations.
