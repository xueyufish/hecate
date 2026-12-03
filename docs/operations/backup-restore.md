# Backup and Restore Runbook

How to back up and restore Hecate's data stores through the built-in Backup & Recovery API. The API coordinates backups across PostgreSQL, Qdrant, MinIO, and the filesystem, tracks each backup as a `BackupRecord`, and supports point-in-time restore with conflict policies.

All endpoints live under `/api/system` and require Platform Admin identity. Admin access is bootstrapped at deploy time: set `PLATFORM_ADMIN_API_KEYS` (comma-separated admin tokens matched against the request bearer credential) and/or `PLATFORM_ADMIN_EMAILS` (comma-separated emails of JWT-authenticated admin users). With both empty, no caller is a platform admin. Credential-less requests get 401; authenticated non-admins get 403. Endpoints are defined in `src/hecate/ops/api/backup.py`; orchestration logic lives in `hecate.ops.backup`.

---

## What gets backed up

Hecate stores data across four backends. A backup can cover all of them or any subset:

| Scope code | Backend | Contents |
|-----------|---------|----------|
| `pg` | PostgreSQL | Agents, workflows, sessions, execution event logs, checkpoint caches, knowledge-base metadata, audit records, budgets, feature flags |
| `qdrant` | Qdrant | Vector embeddings for knowledge bases (RAG retrieval index) |
| `minio` | MinIO | Uploaded source documents, object attachments |
| `fs` | Filesystem | AgentEnvironment working files, offloaded context |
| `all` | All of the above | Full snapshot (default) |

---

## Storage backends and configuration

Backup artifacts, business originals (knowledge files), and audit archives all
move through one shared object storage interface,
`hecate.core.storage.ObjectStorage`. A **logical storage name** resolves from
settings to a concrete bucket:

| Logical name | Settings | Default bucket |
|--------------|----------|----------------|
| `backup` | `BACKUP_STORAGE_TYPE` + `MINIO_*` / `BACKUP_S3_*`, `BACKUP_MINIO_BUCKET` | `hecate-backups` |
| `primary-data` | `MINIO_URL`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_BUCKET` | `hecate` |
| `audit-archive` | `MINIO_*` + `AUDIT_ARCHIVE_BUCKET` | `hecate-audit-archive` |

Supported backup backends (`BACKUP_STORAGE_TYPE`):

- `minio` — the dedicated `BACKUP_MINIO_BUCKET` on the `MINIO_*` endpoint
  (default).
- `s3` — S3-compatible external storage via `BACKUP_S3_BUCKET`,
  `BACKUP_S3_ACCESS_KEY`, `BACKUP_S3_SECRET_KEY`, `BACKUP_S3_ENDPOINT`, and
  `BACKUP_S3_REGION`. An empty `BACKUP_S3_ENDPOINT` targets AWS S3
  (`s3.amazonaws.com`, TLS on); custom endpoints may carry an `http://` or
  `https://` scheme (bare hosts default to TLS).

Both entries use the `minio` SDK (declared in the `rag` dependency extra —
there is no separate boto3 dependency). Keep the three buckets distinct:
backup artifacts, business originals, and audit archives each keep their own
configuration boundary.

Object layout is unchanged and stays compatible with backups written by
earlier versions: `<timestamp>/<scope>/…`, `<timestamp>/manifest.json`, and
`wal/…`, where `<timestamp>` is `YYYYMMDD_HHMMSS` in UTC.

For downstream callers (M2-T1 Harness Offload, M2-T5 Skill archiving), resolve
a logical name once and address objects by key:

```python
from hecate.core.storage import create_object_storage, LOGICAL_PRIMARY_DATA

storage = create_object_storage(LOGICAL_PRIMARY_DATA)
await storage.upload("skills/demo/skill.json", payload, content_type="application/json")
data = await storage.download("skills/demo/skill.json")   # raises ObjectNotFoundError if absent
for meta in await storage.list_objects(prefix="skills/demo/"):
    ...  # meta.key, meta.size_bytes, meta.last_modified
```

Implementations available for injection: `S3ObjectStorage` (MinIO / AWS S3),
`LocalFileObjectStorage` (explicit root directory), and
`InMemoryObjectStorage` (tests). Missing objects raise `ObjectNotFoundError`
from `download`; `exists`/`delete` return `False` only for confirmed-absent
keys, and every other backend failure propagates to the caller.

---

## Create a backup

### `POST /api/system/backups`

Create a new backup. The request body takes a single `scope` field:

```bash
curl -X POST http://localhost:8000/api/system/backups \
  -H "Authorization: Bearer $HECATE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"scope": "all"}'
```

The response is a `BackupRecord` with the backup's `id`, `status`, `scope`, timestamps, and storage location. `scope` accepts `all` (default), `pg`, `qdrant`, `minio`, or `fs`.

For a PostgreSQL-only backup:

```bash
curl -X POST http://localhost:8000/api/system/backups \
  -H "Authorization: Bearer $HECATE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"scope": "pg"}'
```

---

## List and inspect backups

### `GET /api/system/backups`

List backup records, optionally filtered by status, capped at 200:

```bash
curl "http://localhost:8000/api/system/backups?status=completed&limit=50" \
  -H "Authorization: Bearer $HECATE_API_KEY"
```

### `GET /api/system/backups/{backup_id}`

Get the full record for one backup:

```bash
curl http://localhost:8000/api/system/backups/$BACKUP_ID \
  -H "Authorization: Bearer $HECATE_API_KEY"
```

### `POST /api/system/backups/{backup_id}/verify`

Trigger verification of a backup's integrity (checks the artifact is readable and complete):

```bash
curl -X POST http://localhost:8000/api/system/backups/$BACKUP_ID/verify \
  -H "Authorization: Bearer $HECATE_API_KEY"
```

Verification should be part of every backup schedule — an unverified backup is not known to be restorable.

---

## Restore

### `POST /api/system/restore`

Restore data from a backup. **Restores are gated behind `confirm: true`** — the API rejects the request with HTTP 400 if it is missing.

```bash
curl -X POST http://localhost:8000/api/system/restore \
  -H "Authorization: Bearer $HECATE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "backup_id": "'"$BACKUP_ID"'",
    "scope": "all",
    "conflict": "fail",
    "confirm": true
  }'
```

Request fields:

| Field | Type | Purpose |
|-------|------|---------|
| `backup_id` | UUID | The backup to restore from (required) |
| `scope` | `all` \| `pg` \| `qdrant` \| `minio` \| `fs` | Which backends to restore (default `all`) |
| `workspace_id` | UUID \| null | Restrict restore to a single workspace (optional) |
| `conflict` | `replace` \| `merge` \| `fail` | How to handle conflicting existing data (default `fail`) |
| `confirm` | bool | Must be `true`; otherwise the request is rejected |
| `pitr_timestamp` | ISO 8601 \| null | Point-in-time target for PostgreSQL restore (optional) |

Conflict policies:

- **`fail`** (default) — abort the restore if any conflict is found. Safest; use when you expect the target to be empty or the backup to be authoritative.
- **`replace`** — overwrite existing data with the backup's contents.
- **`merge`** — keep existing data and add only what is missing.

The response is a `RestoreResponse` with `status`, `details`, and an optional `error`:

```json
{"status": "completed", "details": {"pg": {"rows_restored": 12345}}, "error": null}
```

---

## Recommended backup schedule

Run a full (`scope: "all"`) backup daily and verify it immediately:

```bash
# 1. Create
BACKUP_ID=$(curl -s -X POST http://localhost:8000/api/system/backups \
  -H "Authorization: Bearer $HECATE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"scope": "all"}' | python -c "import sys,json; print(json.load(sys.stdin)['id'])")

# 2. Verify
curl -X POST "http://localhost:8000/api/system/backups/$BACKUP_ID/verify" \
  -H "Authorization: Bearer $HECATE_API_KEY"
```

Schedule this via cron, a Kubernetes `CronJob`, or your platform's scheduler. Retain backups per your organization's data-retention policy, and periodically test a restore into a staging environment — a backup that has never been restored is an assumption, not a guarantee.

---

## Point-in-time recovery (PITR)

For PostgreSQL, pass `pitr_timestamp` to restore the database to a specific moment rather than the backup's snapshot time. This requires PostgreSQL WAL archiving to be enabled on the database server (outside Hecate). Use PITR when a bad change was committed after the backup and you want to rewind to just before it.

```bash
curl -X POST http://localhost:8000/api/system/restore \
  -H "Authorization: Bearer $HECATE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "backup_id": "'"$BACKUP_ID"'",
    "scope": "pg",
    "pitr_timestamp": "2026-08-11T03:00:00Z",
    "conflict": "replace",
    "confirm": true
  }'
```

> **Caution** — PITR for `pg` rewinds the *entire* database, not a single workspace. For workspace-scoped restore, use `workspace_id` without `pitr_timestamp`.

---

## Restore decision tree

```
What went wrong?
│
├── Single workspace corrupted
│   → scope: "all", workspace_id: <id>, conflict: "replace"
│
├── Bad migration / schema change
│   → See Rollback Runbook Path 2 first (alembic downgrade is faster)
│   → If downgrade is irreversible, restore scope: "pg"
│
├── Bad data committed after the backup
│   → scope: "pg", pitr_timestamp: <moment before the bad change>, conflict: "replace"
│
└── Catastrophic loss (whole cluster)
    → scope: "all", conflict: "fail" (into a clean target)
```

---

## Verify against a real MinIO

Exercise the full path against a real MinIO before relying on it in
production:

```bash
# 1. Start the infrastructure stack (includes MinIO on localhost:9000)
docker compose -f docker/docker-compose.yml up -d minio

# 2. Point the app at it (the minio SDK ships in the `rag` extra:
#    uv sync --extra dev --extra scheduling --extra rag)
export MINIO_URL=localhost:9000
export MINIO_ACCESS_KEY=... MINIO_SECRET_KEY=...
export BACKUP_STORAGE_TYPE=minio

# 3. Create a backup, verify it, then restore into a clean target:
#    POST /api/system/backups {"scope": "all"}  ->  backup id
#    POST /api/system/backups/{id}/verify
#    POST /api/system/restore {"backup_id": id, "scope": "minio", "confirm": true}
# 4. Compare object keys and bytes between the primary and backup buckets
#    (mc mirror --dry-run, or the ObjectStorage list/download calls above).
```

Restores of knowledge originals pick objects by the tenant's authorized
document paths; audit archiving uploads the exported JSON **before** source
records are deleted, so an upload failure leaves the records in place.

---

## See also

- [Rollback Runbook](rollback.md) — code-level and feature-flag rollback (often faster than a full restore)
- [Deploy to production — Backup and recovery](../how-to/deploy-production.md#backup-and-recovery) — operational backup strategy in the deployment guide
- [Migrating from AgentStateStore](../migrations/agent-state-store.md) — breaking schema changes that may affect restore compatibility
