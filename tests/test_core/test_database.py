"""Production database entry gate (M1-T3 / C).

The application engine factory accepts PostgreSQL only; SQLite/MySQL URLs
fail before any engine is created unless the explicit development opt-in is
set. The durable seam's ``postgres`` backend refuses the same URLs so the
backend name stays an honest contract.
"""

from __future__ import annotations

import pytest

from hecate.core.database import (
    UnsupportedProductionDialectError,
    create_engine_from_url,
)


@pytest.mark.parametrize("scheme", ["postgresql", "postgresql+asyncpg"])
def test_postgresql_url_creates_engine(scheme: str) -> None:
    engine = create_engine_from_url(f"{scheme}://hecate:hecate@localhost:5432/hecate")
    assert engine.url.drivername == "postgresql+asyncpg"


def test_sqlite_url_refused_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HECATE_ALLOW_NON_PG", raising=False)
    with pytest.raises(UnsupportedProductionDialectError, match="HECATE_ALLOW_NON_PG=1"):
        create_engine_from_url("sqlite+aiosqlite://")


def test_mysql_url_refused_even_with_dev_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HECATE_ALLOW_NON_PG", "1")
    with pytest.raises(UnsupportedProductionDialectError, match="requires a PostgreSQL"):
        create_engine_from_url("mysql+aiomysql://user:pass@localhost:3306/db")


def test_sqlite_url_allowed_with_explicit_dev_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HECATE_ALLOW_NON_PG", "1")
    engine = create_engine_from_url("sqlite+aiosqlite://")
    assert engine.url.drivername == "sqlite+aiosqlite"


def test_unsupported_scheme_still_raises_value_error() -> None:
    with pytest.raises(ValueError, match="Unsupported database dialect"):
        create_engine_from_url("oracle+cx_oracle://user@host/db")


def test_durable_postgres_backend_refuses_sqlite_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """backend=postgres over a SQLite URL would silently downgrade the seam."""
    from hecate.core.composition.durable_platform import _build_suite
    from hecate.core.config import Settings

    monkeypatch.setenv("HECATE_DURABLE_BACKEND", "postgres")
    monkeypatch.setenv("HECATE_ALLOW_NON_PG", "1")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///./downgraded.db")
    settings = Settings()
    monkeypatch.setattr("hecate.core.composition.durable_platform.settings", settings)
    with pytest.raises(UnsupportedProductionDialectError, match="HECATE_DURABLE_BACKEND=postgres requires"):
        _build_suite()
