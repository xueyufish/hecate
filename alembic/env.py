from __future__ import annotations

import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
# Registers the full platform model set (including the studio engine-layer
# tables) on Base.metadata — plain `alembic upgrade head` loads only this
# file, and the baseline must build every retained table without help from
# the application import graph.
import hecate.models  # noqa: F401

from hecate.core.database import Base, async_postgresql_url
from hecate_durable.storage import Base as DurableBase

config = context.config
database_url = os.getenv("DATABASE_URL") or config.get_main_option("sqlalchemy.url") or ""
config.set_main_option("sqlalchemy.url", async_postgresql_url(database_url, entry_point="Alembic").replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# The baseline owns both schemas: the platform tables and the durable-execution
# core's package-owned tables. Autogenerate and the drift gate compare against
# the pair together.
target_metadata = [Base.metadata, DurableBase.metadata]

LOCK_TIMEOUT_SECONDS = os.getenv("ALEMBIC_LOCK_TIMEOUT", "2s")


def _apply_lock_timeout(connection):
    if connection.dialect.name != "postgresql":
        return

    from sqlalchemy import text

    connection.execute(text(f"SET lock_timeout = '{LOCK_TIMEOUT_SECONDS}'"))


def run_migrations_offline():
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    _apply_lock_timeout(connection)
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations():
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.begin() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online():
    import asyncio
    import sys

    if sys.platform == "win32":
        # psycopg requires a selector loop on Windows. Keep that local to
        # Alembic so an in-process command leaves the caller's policy intact.
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(run_async_migrations())
    else:
        asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
