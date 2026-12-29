"""Readiness checks for deployment and the PostgreSQL/MinIO reference stack."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import text

from hecate.core.config import settings
from hecate.core.database import async_session_factory
from hecate.core.storage import (
    LOGICAL_AUDIT_ARCHIVE,
    LOGICAL_BACKUP,
    LOGICAL_PRIMARY_DATA,
    LOGICAL_SKILL_PACKAGES,
    ObjectStorage,
    create_object_storage,
    resolve_logical_storage,
)

LLM_CREDENTIAL_ENV_VARS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ZAI_API_KEY")


@dataclass
class CheckResult:
    """One preflight result, without connection parameters or tool output."""

    name: str
    passed: bool
    level: str
    detail: str = ""


def source_storage_names() -> tuple[str, ...]:
    """Return the persistent object namespaces enabled for the reference stack."""
    names = (LOGICAL_PRIMARY_DATA, LOGICAL_SKILL_PACKAGES)
    if settings.AUDIT_ARCHIVE_ENABLED:
        if settings.AUDIT_ARCHIVE_STORAGE != "minio":
            raise ValueError("The reference stack requires object storage for audit archives")
        names += (LOGICAL_AUDIT_ARCHIVE,)
    return names


def storage_identity(name: str) -> tuple[str, str]:
    """Return physical routing identity without authentication parameters."""
    config = resolve_logical_storage(name)
    return config.endpoint.lower(), config.bucket


async def _check_database() -> CheckResult:
    try:
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
        return CheckResult("database", True, "FAIL", "OK")
    except Exception:
        return CheckResult("database", False, "FAIL", "Connection or SELECT failed")


async def _check_alembic_head() -> CheckResult:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        expected = set(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())
        async with async_session_factory() as session:
            current = set((await session.scalars(text("SELECT version_num FROM alembic_version"))).all())
        if expected and current == expected:
            return CheckResult("alembic_head", True, "FAIL", "Database matches application heads")
        return CheckResult("alembic_head", False, "FAIL", "Database revisions differ from application heads")
    except Exception:
        return CheckResult("alembic_head", False, "FAIL", "Could not resolve application and database revisions")


async def _check_permissions() -> CheckResult:
    try:
        async with async_session_factory() as session:
            passed = bool(
                await session.scalar(
                    text(
                        """
                        SELECT NOT pg_is_in_recovery()
                          AND NOT current_setting('transaction_read_only')::boolean
                          AND has_database_privilege(current_database(), 'CONNECT')
                          AND has_schema_privilege('public', 'USAGE')
                          AND EXISTS (
                            SELECT 1 FROM pg_tables WHERE schemaname = 'public'
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM pg_class c
                            JOIN pg_namespace n ON n.oid = c.relnamespace
                            WHERE CASE
                              WHEN n.nspname != 'public' THEN false
                              WHEN c.relkind IN ('r', 'p') THEN
                                NOT has_table_privilege(c.oid, 'SELECT')
                                OR NOT has_table_privilege(c.oid, 'INSERT')
                                OR NOT has_table_privilege(c.oid, 'UPDATE')
                                OR NOT has_table_privilege(c.oid, 'DELETE')
                              WHEN c.relkind = 'S' THEN NOT has_sequence_privilege(c.oid, 'USAGE')
                              ELSE false
                            END
                          )
                        """
                    )
                )
            )
    except Exception:
        passed = False
    detail = "Writable PostgreSQL and business privileges confirmed" if passed else "Check PostgreSQL mode and grants"
    return CheckResult("postgres_privileges", passed, "FAIL", detail)


async def _check_redis() -> CheckResult:
    if settings.SESSION_STATE_STORE_BACKEND not in {"redis", "tiered"}:
        return CheckResult("redis", True, "WARN", "Redis session state is disabled")
    try:
        import redis.asyncio as aioredis

        async with aioredis.from_url(settings.SESSION_STATE_REDIS_URL, socket_timeout=5) as client:
            await client.ping()
        return CheckResult("redis", True, "WARN", "OK")
    except Exception:
        return CheckResult("redis", False, "WARN", "Redis ping failed")


async def _check_disk_space() -> CheckResult:
    try:
        free_gb = shutil.disk_usage("/").free / (1024**3)
        return CheckResult("disk_space", free_gb >= 1, "FAIL", f"{free_gb:.1f} GB free")
    except OSError:
        return CheckResult("disk_space", False, "WARN", "Could not measure available disk space")


async def _check_env_vars() -> CheckResult:
    if not settings.DATABASE_URL:
        return CheckResult("env_vars", False, "FAIL", "Missing DATABASE_URL")
    return CheckResult("env_vars", True, "FAIL", "All present")


async def _check_llm_credentials() -> CheckResult:
    """Warn if the deployment has no configured credentials for chat."""
    detected = [v for v in LLM_CREDENTIAL_ENV_VARS if os.environ.get(v)]
    if detected:
        return CheckResult("llm_credentials", True, "WARN", f"found: {', '.join(detected)}")
    return CheckResult(
        "llm_credentials",
        False,
        "WARN",
        f"none of {', '.join(LLM_CREDENTIAL_ENV_VARS)} set — chat requests will fail",
    )


async def probe_storage(storage: ObjectStorage) -> bool:
    """Verify list, write, read-back and cleanup using a dedicated random key."""
    key = f"_hecate_preflight/{uuid.uuid4().hex}"
    payload = uuid.uuid4().bytes
    try:
        await storage.upload(key, payload)
        listed = await storage.list_objects(key)
        matches = any(obj.key == key and obj.size_bytes == len(payload) for obj in listed)
        verified = matches and await storage.download(key) == payload
    finally:
        await storage.delete(key)
    return verified and not await storage.exists(key)


async def _check_storage(name: str) -> CheckResult:
    try:
        config = resolve_logical_storage(name)
        if not all((config.endpoint, config.bucket, config.access_key, config.secret_key)):
            return CheckResult(name, False, "FAIL", "Incomplete object storage configuration")
        async with asyncio.timeout(15):
            passed = await probe_storage(create_object_storage(name))
        detail = "Read/write/list/delete verified" if passed else "Probe bytes or cleanup could not be verified"
        return CheckResult(name, passed, "FAIL", detail)
    except Exception:
        return CheckResult(name, False, "FAIL", "Object storage probe failed")


async def _check_storage_mapping() -> CheckResult:
    try:
        distinct = storage_identity(LOGICAL_BACKUP) not in {storage_identity(name) for name in source_storage_names()}
    except ValueError:
        return CheckResult("storage_mapping", False, "FAIL", "Unsupported source or backup storage configuration")
    detail = "Backup destination is distinct" if distinct else "Backup destination overlaps a source bucket"
    return CheckResult("storage_mapping", distinct, "FAIL", detail)


async def _check_reference_config() -> CheckResult:
    missing = []
    if settings.HECATE_DURABLE_BACKEND != "postgres" or settings.HECATE_DURABLE_WORKER != "on":
        missing.append("PostgreSQL durable worker")
    if len(settings.JWT_SECRET) < 32:
        missing.append("JWT_SECRET of at least 32 characters")
    mode = os.environ.get("HECATE_REFERENCE_MODE")
    project = os.environ.get("HECATE_REFERENCE_PROJECT", "")
    if mode not in {"source", "recovery"} or not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", project):
        missing.append("valid reference mode and Compose project")
    if settings.SANDBOX_POOL_ENABLED:
        return CheckResult(
            "reference_config", False, "FAIL", "Browser Sandbox requires a separately managed deployment"
        )
    return CheckResult("reference_config", not missing, "FAIL", ", ".join(missing) or "Core configuration verified")


def _client_major(tool: str) -> int:
    executable = shutil.which(tool)
    if executable is None:
        raise RuntimeError("PostgreSQL client tool is missing")
    result = subprocess.run(  # noqa: S603
        [executable, "--version"], capture_output=True, text=True, check=True, timeout=5
    )
    match = re.search(r"\(PostgreSQL\)\s+(\d+)", result.stdout)
    if match is None:
        raise RuntimeError("Unknown PostgreSQL tool version")
    return int(match[1])


async def _check_database_tools() -> CheckResult:
    try:
        async with async_session_factory() as session:
            version = await session.scalar(text("SHOW server_version_num"))
        major = int(version) // 10000
        clients = await asyncio.gather(*(asyncio.to_thread(_client_major, t) for t in ("pg_dump", "pg_restore")))
        compatible = all(client == major for client in clients)
        detail = f"PostgreSQL client and server major {major}" if compatible else "Client and server majors differ"
        return CheckResult("postgres_tools", compatible, "FAIL", detail)
    except Exception:
        return CheckResult("postgres_tools", False, "FAIL", "Could not verify pg_dump and pg_restore versions")


async def run_checks(*, reference: bool = False) -> list[CheckResult]:
    """Check general deployment readiness and, when requested, reference prerequisites."""
    checks = list(
        await asyncio.gather(
            _check_database(),
            _check_alembic_head(),
            _check_redis(),
            _check_disk_space(),
            _check_env_vars(),
            _check_llm_credentials(),
        )
    )
    if reference:
        resolved = await _check_storage_mapping()
        checks.append(resolved)
        checks.extend(await asyncio.gather(_check_permissions(), _check_database_tools(), _check_reference_config()))
        if resolved.passed:
            names = (*source_storage_names(), LOGICAL_BACKUP)
            checks.extend(await asyncio.gather(*(_check_storage(name) for name in names)))
    return checks


def main() -> int:
    """Emit a readiness report to standard output and fail on blocking checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", action="store_true")
    checks = asyncio.run(run_checks(reference=parser.parse_args().reference))
    ready = all(result.passed or result.level != "FAIL" for result in checks)
    print(json.dumps({"ready": ready, "checks": [asdict(result) for result in checks]}))
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
