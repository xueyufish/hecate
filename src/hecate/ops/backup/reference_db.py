"""PostgreSQL snapshot and recovery evidence for the reference deployment."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings

REFERENCE_TABLES = (
    "runs",
    "tasks",
    "durable_submission",
    "durable_command",
    "durable_accepted_decision",
    "durable_task_state",
    "durable_harness_checkpoint",
    "durable_harness_run_record",
    "durable_lease",
    "durable_action_intent",
    "durable_action_outcome",
    "action_claims",
    "approval_authority",
    "durable_local_approvals",
    "kill_switch_freezes",
    "kill_switch_audits",
    "evidences",
    "skill_versions",
)
LIFECYCLE = {
    "queued": "in_flight",
    "submitted": "in_flight",
    "accepted": "in_flight",
    "waiting": "waiting",
    "completed": "terminal",
    "pending_reconciliation": "reconciliation",
    "running": "in_flight",
    "waiting_input": "waiting",
    "waiting_approval": "waiting",
    "succeeded": "terminal",
    "failed": "terminal",
    "cancelled": "terminal",
    "reconciliation_required": "reconciliation",
}


class DatabaseEvidence(BaseModel, extra="forbid"):
    """Database revision, durable facts and their row-level fingerprint."""

    version_num: int
    revisions: list[str]
    counts: dict[str, int]
    row_digest: str


class ReferenceBackupError(RuntimeError):
    """A sanitized reason suitable for operator reports."""


async def cluster_id(session: AsyncSession) -> str:
    """Read the cluster identity without including any of its connection settings."""
    value = await session.scalar(text("SELECT system_identifier::text FROM pg_control_system()"))
    if not isinstance(value, str) or not value.isdecimal():
        raise ReferenceBackupError("postgres_identity_unavailable")
    return value


async def public_tables(session: AsyncSession) -> list[str]:
    """Read the application table names in stable order."""
    result = await session.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"))
    return list(result)


async def lock_snapshot(session: AsyncSession) -> str:
    """Freeze table writes and export one repeatable snapshot for pg_dump."""
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    tables = await public_tables(session)
    if not set(REFERENCE_TABLES).issubset(tables):
        raise ReferenceBackupError("incomplete_database_schema")
    quoted = [session.get_bind().dialect.identifier_preparer.quote_identifier(name) for name in tables]
    await session.execute(
        text("LOCK TABLE " + ", ".join(f"public.{name}" for name in quoted) + " IN SHARE MODE NOWAIT")
    )
    snapshot = await session.scalar(text("SELECT pg_export_snapshot()"))
    if not isinstance(snapshot, str) or not re.fullmatch(r"[0-9A-Fa-f-]+", snapshot):
        raise ReferenceBackupError("postgres_snapshot_unavailable")
    return snapshot


async def database_evidence(session: AsyncSession) -> DatabaseEvidence:
    """Fingerprint governance rows and classify work without changing any state."""
    await session.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    version = await session.scalar(text("SHOW server_version_num"))
    revisions = list(await session.scalars(text("SELECT version_num FROM alembic_version ORDER BY 1")))
    expected = set(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())
    if not expected or set(revisions) != expected:
        raise ReferenceBackupError("database_revision_mismatch")

    fingerprint = hashlib.sha256()
    counts: dict[str, int] = {}
    for table in REFERENCE_TABLES:
        query = text(f'SELECT to_jsonb(r)::text COLLATE "C" FROM public.{table} AS r ORDER BY 1')  # noqa: S608
        rows = await session.stream_scalars(query)
        count = 0
        fingerprint.update(table.encode() + b"\x00")
        async for row in rows:
            fingerprint.update(row.encode() + b"\n")
            count += 1
        counts[table] = count

    counts.update(dict.fromkeys(("in_flight", "waiting", "terminal", "reconciliation", "unclassified"), 0))
    states = await session.execute(text("SELECT lifecycle_state, count(*) FROM durable_task_state GROUP BY 1"))
    for state, count in states:
        counts[LIFECYCLE.get(state, "unclassified")] += count

    run_counts = dict.fromkeys(("in_flight", "waiting", "terminal", "reconciliation", "unclassified"), 0)
    runs = await session.execute(text("SELECT projection->>'state', count(*) FROM runs GROUP BY 1"))
    for state, count in runs:
        run_counts[LIFECYCLE.get(state, "unclassified")] += count
    counts.update({f"run_{key}": count for key, count in run_counts.items()})

    classifications = await session.execute(
        text(
            """
            SELECT
              (SELECT count(*) FROM durable_action_outcome WHERE outcome = 'succeeded'),
              (SELECT count(*) FROM durable_action_intent i
               LEFT JOIN durable_action_outcome o USING (action_key)
               WHERE i.side_effect_class != 'readonly'
                 AND (o.outcome = 'unknown' OR (o.action_key IS NULL AND i.claim_token > 0
                                               AND i.side_effect_class != 'idempotent_write'))),
              (SELECT count(*) FROM approval_authority WHERE consumed_by_invocation_id IS NOT NULL),
              (SELECT count(*) FROM approval_authority WHERE revoked),
              (SELECT count(*) FROM kill_switch_freezes WHERE released_at IS NULL)
            """
        )
    )
    counts.update(
        zip(
            (
                "succeeded_actions",
                "pending_reconciliation",
                "consumed_approvals",
                "revoked_approvals",
                "active_freezes",
            ),
            classifications.one(),
            strict=True,
        )
    )
    return DatabaseEvidence(
        version_num=int(version), revisions=revisions, counts=counts, row_digest=fingerprint.hexdigest()
    )


async def unresolved_records(session: AsyncSession) -> list[dict[str, str]]:
    """Report a bounded list of stable, pseudonymized operator review records."""
    rows = await session.execute(
        text(
            """
            SELECT category, reference FROM (
              SELECT 'run_' || (projection->>'state') AS category, id::text AS reference
                FROM runs
               WHERE projection->>'state' IN ('queued', 'running', 'waiting', 'waiting_input',
                                              'waiting_approval', 'reconciliation_required')
              UNION ALL
              SELECT 'approval_pending', approval_ref
                FROM approval_authority
               WHERE judgment = 'pending' AND NOT revoked AND NOT deleted
              UNION ALL
              SELECT 'action_pending_reconciliation', i.action_key
                FROM durable_action_intent i LEFT JOIN durable_action_outcome o USING (action_key)
               WHERE i.side_effect_class != 'readonly'
                 AND (o.outcome = 'unknown' OR (o.action_key IS NULL AND i.claim_token > 0
                                               AND i.side_effect_class != 'idempotent_write'))
            ) AS records
            ORDER BY category COLLATE "C", reference COLLATE "C"
            LIMIT 100
            """
        )
    )
    return [
        {"category": category, "reference_sha256": hashlib.sha256(reference.encode()).hexdigest()}
        for category, reference in rows
    ]


async def package_references(session: AsyncSession) -> AsyncIterator[tuple[str, str, str]]:
    """Yield frozen package references while refusing partial or cross-workspace bindings."""
    query = text(
        """
        SELECT package_storage, package_object_key, package_sha256, workspace_id::text
        FROM skill_versions
        WHERE package_storage IS NOT NULL OR package_object_key IS NOT NULL OR package_sha256 IS NOT NULL
        """
    )
    rows = await session.stream(query)
    async for storage, key, sha256, workspace in rows:
        if not all((storage, key, sha256, workspace)) or not key.startswith(f"{workspace}/"):
            raise ReferenceBackupError("invalid_skill_reference")
        yield storage, key, sha256


async def artifact_references(session: AsyncSession) -> AsyncIterator[tuple[str, str, str]]:
    """Yield recovery object pointers explicitly stored with Artifact evidence."""
    rows = await session.stream(text("SELECT workspace_id::text, provenance FROM evidences WHERE NOT deleted"))
    async for workspace, provenance in rows:
        reference = provenance.get("artifact_object") if isinstance(provenance, dict) else None
        if reference is None:
            continue
        if not isinstance(reference, dict):
            raise ReferenceBackupError("invalid_artifact_object_reference")
        storage, key, digest = (reference.get(field) for field in ("storage", "object_key", "sha256"))
        if (
            not isinstance(storage, str)
            or not isinstance(key, str)
            or not key.startswith(f"{workspace}/")
            or not isinstance(digest, str)
        ):
            raise ReferenceBackupError("invalid_artifact_object_reference")
        yield storage, key, digest


def offload_refs(value: object) -> set[str]:
    """Find persisted native Offload references inside structured evidence."""
    if isinstance(value, dict):
        if value.get("offloaded") is True and isinstance(value.get("object_ref"), str):
            return {value["object_ref"]}
        result: set[str] = set()
        for child in value.values():
            result.update(offload_refs(child))
        return result
    if isinstance(value, list):
        result = set()
        for child in value:
            result.update(offload_refs(child))
        return result
    return set()


async def offload_references(session: AsyncSession) -> set[str]:
    """Collect durable structured Offload references using the persisted formats."""
    query = text(
        """
        SELECT body FROM durable_harness_checkpoint
        UNION ALL SELECT normalized_content FROM evidences
        UNION ALL SELECT projection FROM runs
        UNION ALL SELECT detail FROM durable_harness_run_record
        """
    )
    references: set[str] = set()
    rows = await session.stream_scalars(query)
    async for value in rows:
        references.update(offload_refs(value))
    return references


def _postgres_tool(tool: str, args: list[str]) -> None:
    url = make_url(settings.DATABASE_URL)
    if url.drivername.split("+")[0] != "postgresql" or not all((url.host, url.database, url.username, url.password)):
        raise ReferenceBackupError("invalid_postgres_connection")
    executable = shutil.which(tool)
    if executable is None:
        raise ReferenceBackupError(f"{tool}_unavailable")

    # The password is supplied only through libpq's environment.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(
        PGHOST=str(url.host),
        PGPORT=str(url.port or 5432),
        PGUSER=str(url.username),
        PGDATABASE=str(url.database),
        PGPASSWORD=str(url.password),
        PGCONNECT_TIMEOUT="5",
    )
    result = subprocess.run(  # noqa: S603
        [executable, "--no-password", *args], env=env, capture_output=True, timeout=900, check=False
    )
    if result.returncode:
        raise ReferenceBackupError(f"{tool}_failed")


async def dump_snapshot(snapshot: str, path: Path) -> None:
    """Capture the same database snapshot used for reference checks."""
    await asyncio.to_thread(_postgres_tool, "pg_dump", ["--format=custom", f"--snapshot={snapshot}", f"--file={path}"])


async def restore_database(path: Path) -> None:
    """Restore atomically into the already verified empty target database."""
    await asyncio.to_thread(
        _postgres_tool,
        "pg_restore",
        ["--single-transaction", "--exit-on-error", "--no-owner", "--no-privileges", "--dbname=hecate", str(path)],
    )
