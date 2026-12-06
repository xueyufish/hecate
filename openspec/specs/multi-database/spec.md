# multi-database Specification

## Purpose

Defines the database backend contract after the PostgreSQL convergence (M1-T3):
PostgreSQL is the only supported production backend. The platform's SQLite
path is available for development with `HECATE_ALLOW_NON_PG=1`.

## Requirements

### Requirement: PostgreSQL as the production backend
The system SHALL run the platform application and the durable-execution core on PostgreSQL via the `DATABASE_URL` environment variable, with the dialect detected from the URL scheme.

#### Scenario: PostgreSQL backend
- **WHEN** `DATABASE_URL` is set to a PostgreSQL scheme (`postgresql+asyncpg://`, `postgresql+psycopg://`, or `postgresql://`)
- **THEN** the system SHALL create an async engine with connection pooling (pool_size=20, max_overflow=10)

#### Scenario: Non-PostgreSQL production refusal
- **WHEN** `DATABASE_URL` is a MySQL URL, or is a SQLite URL without `HECATE_ALLOW_NON_PG`
- **THEN** the system SHALL raise `UnsupportedProductionDialectError` before engine creation and describe how to configure a PostgreSQL URL

### Requirement: Development-only SQLite opt-in
The platform SHALL allow SQLite engine creation for local development with `HECATE_ALLOW_NON_PG=1`. Alembic and the PostgreSQL durable backend SHALL require a PostgreSQL URL.

#### Scenario: SQLite dev backend
- **WHEN** the opt-in is set and `DATABASE_URL` is `sqlite+aiosqlite:///path/to/db.sqlite3` or `sqlite+aiosqlite://` (in-memory)
- **THEN** the system SHALL create an async engine without connection pooling (poolclass=StaticPool for in-memory, or no pool options for file-based)

#### Scenario: Unsupported database URL
- **WHEN** `DATABASE_URL` uses an unsupported scheme (e.g., `oracle+cx_oracle://`)
- **THEN** the system SHALL raise a `ValueError` at startup with a message listing supported backends

### Requirement: PostgreSQL-owned schema artifacts
The migration baseline, ORM partial indexes, and drift checks SHALL target PostgreSQL semantics: partial indexes (`postgresql_where`), PostgreSQL-native constraints, and the drift gate against a real PostgreSQL database. Cross-database portability is no longer a schema requirement.

#### Scenario: Baseline targets PostgreSQL
- **WHEN** the migration baseline runs on an empty PostgreSQL database
- **THEN** the resulting schema SHALL match the platform and durable ORM metadatas (verified by the drift gate)
