"""Async SQLAlchemy engine, session factory, and declarative base.

Creates the async database engine and session maker from
:class:`hecate.core.config.Settings`, and provides the ``Base`` declarative
base class that every ORM model inherits from.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool

from hecate.core.config import settings

SUPPORTED_DIALECTS = ("postgresql", "mysql", "sqlite")

# Explicit development opt-in that keeps the legacy SQLite engine path alive for
# local experiments. Production entries never set it; tests build their own
# in-memory engines directly and do not depend on it.
_ALLOW_NON_PG_ENV = "HECATE_ALLOW_NON_PG"


class UnsupportedProductionDialectError(RuntimeError):
    """Raised before engine creation when the URL is not PostgreSQL."""


def require_postgresql_url(url: str, *, entry_point: str = "DATABASE_URL") -> None:
    """Reject non-PostgreSQL database URLs at PostgreSQL-only entry points."""
    dialect = url.split("://", 1)[0].split("+", 1)[0]
    if dialect != "postgresql":
        raise UnsupportedProductionDialectError(
            f"{entry_point} requires a PostgreSQL DATABASE_URL (got {dialect!r}). "
            "Set DATABASE_URL to postgresql+asyncpg://... or postgresql+psycopg://... "
            "See docs/migrations/README.md for cutover steps."
        )


def async_postgresql_url(url: str, *, entry_point: str = "Hecate") -> str:
    """Validate a PostgreSQL URL and default its async driver to asyncpg."""
    require_postgresql_url(url, entry_point=entry_point)
    return url.replace("postgresql://", "postgresql+asyncpg://", 1) if url.startswith("postgresql://") else url


def create_engine_from_url(url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine with dialect-appropriate pool settings.

    PostgreSQL is the production dialect (pool_size=20, max_overflow=10).
    SQLite is available with the explicit ``HECATE_ALLOW_NON_PG=1``
    development opt-in.

    Raises:
        UnsupportedProductionDialectError: If the URL is MySQL or SQLite without
            the development opt-in.
        ValueError: If the URL scheme is not a supported dialect.
    """
    dialect = url.split("://")[0].split("+")[0]

    if dialect not in SUPPORTED_DIALECTS:
        raise ValueError(f"Unsupported database dialect: {dialect}. Supported: {', '.join(SUPPORTED_DIALECTS)}")

    if dialect == "postgresql":
        return create_async_engine(async_postgresql_url(url), echo=False, pool_size=20, max_overflow=10)

    if dialect == "mysql":
        require_postgresql_url(url, entry_point="Hecate")

    if os.environ.get(_ALLOW_NON_PG_ENV, "").strip().lower() not in ("1", "true", "yes"):
        raise UnsupportedProductionDialectError(
            "Hecate requires a PostgreSQL DATABASE_URL. Set DATABASE_URL to postgresql+asyncpg://... "
            f"or set {_ALLOW_NON_PG_ENV}=1 for a local SQLite experiment."
        )

    # sqlite
    if "://" in url and url.split("://")[1] in ("", "/"):
        # In-memory SQLite — use StaticPool to maintain single connection
        return create_async_engine(
            url,
            echo=False,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    # File-based SQLite — default pool
    return create_async_engine(url, echo=False)


engine = create_engine_from_url(settings.DATABASE_URL)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """Declarative base for all Hecate ORM models.

    Every model class (agents, sessions, messages, etc.) inherits from
    :class:`Base` so that SQLAlchemy can track table metadata and
    relationships in a single registry.
    """


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session.

    On successful handler completion the session is automatically committed.
    If an exception escapes the handler the session is rolled back and the
    exception is re-raised, ensuring the database is never left in a partial
    state.

    Usage::

        @router.get("/items")
        async def list_items(db: AsyncSession = Depends(get_db)):
            ...
    """
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception as exc:
            await session.rollback()
            raise exc
