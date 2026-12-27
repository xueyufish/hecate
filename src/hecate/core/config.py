"""Central application configuration powered by pydantic-settings.

Loads settings from environment variables and an optional ``.env`` file,
providing typed access to database, vector store, object storage, LLM, and
security configuration across the entire application.

This module also bridges ``.env`` values into ``os.environ`` so that
third-party SDKs (LiteLLM and the providers it wraps) can read credentials
the same way they do under Docker Compose's ``env_file:`` injection.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from typing import Annotated, Any, Literal
from uuid import UUID

from dotenv import dotenv_values
from pydantic import BaseModel, Field, HttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = ".env"


def bridge_dotenv_to_environ(
    env_file: str = _ENV_FILE,
    environ: MutableMapping[str, str] | None = None,
) -> int:
    """Export ``.env`` values into the process environment.

    pydantic-settings loads ``.env`` only into the ``Settings`` object, while
    third-party SDKs (LiteLLM) read provider credentials from ``os.environ``
    directly — without this bridge, keys placed in ``.env`` never reach them
    when running on the host (Docker Compose performs the equivalent injection
    via ``env_file:``).

    Real environment variables always win; empty values are skipped so an
    unset credential stays unset rather than becoming a blank string.

    Returns:
        Number of variables exported.
    """
    env = os.environ if environ is None else environ
    exported = 0
    for key, value in dotenv_values(env_file).items():
        if value and key not in env:
            env[key] = value
            exported += 1
    return exported


class AgentIdentityBinding(BaseModel):
    """Operator-approved destination for one enterprise workload subject."""

    workspace_id: UUID
    agent_id: UUID


class AgentIdentityProviderSettings(BaseModel):
    """Trusted introspection source for an organization's non-human identities."""

    issuer: Annotated[str, Field(min_length=1, max_length=255)]
    introspection_url: HttpUrl
    audience: Annotated[str, Field(min_length=1)]
    client_id: Annotated[str, Field(min_length=1)]
    client_secret: SecretStr
    subjects: dict[str, AgentIdentityBinding]


class Settings(BaseSettings):
    """Application-wide settings loaded from environment variables and ``.env``.

    Configuration groups:

    - **Database**: ``DATABASE_URL`` — async PostgreSQL connection string.
    - **Vector Store**: ``VECTOR_STORE_TYPE`` — backend selector (``qdrant``,
      ``chroma``, ``milvus``, or ``weaviate``); ``QDRANT_URL``,
      ``QDRANT_API_KEY`` for Qdrant; ``CHROMA_PERSIST_DIR`` for Chroma;
      ``MILVUS_URI``, ``MILVUS_TOKEN`` for Milvus; ``WEAVIATE_URL``,
      ``WEAVIATE_GRPC_HOST``, ``WEAVIATE_API_KEY`` for Weaviate.
    - **Object Storage**: ``MINIO_URL``, ``MINIO_ACCESS_KEY``,
      ``MINIO_SECRET_KEY``, ``MINIO_BUCKET`` — MinIO/S3-compatible storage
      for uploaded files and parsed documents.
    - **LLM**: provider API keys (``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``,
      ``ZAI_API_KEY``, ...) are not Settings fields — they are consumed by
      LiteLLM via ``os.environ`` and reach it through the module-level
      ``.env`` bridge (see :func:`bridge_dotenv_to_environ`).
    - **Security**: ``HECATE_API_KEYS`` — comma-separated API keys for
      authenticating requests; ``LLM_GUARD_ENABLED`` — toggle input/output
      guardrails; ``RATE_LIMIT_RPM`` — per-key rate limit (requests per
      minute).
    """

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = "postgresql+asyncpg://hecate:hecate@localhost:5432/hecate"

    # SessionStateStore backend selection (session-state-store & horizontal-scaling changes)
    SESSION_STATE_STORE_BACKEND: str = "memory"  # "memory" | "redis" | "postgres" | "tiered"
    SESSION_STATE_TTL_DAYS: int = 7  # idle TTL applied to both Redis EX and PG query filter
    SESSION_STATE_REDIS_URL: str = ""  # Redis connection URL (e.g., "redis://localhost:6379/0")
    SESSION_STATE_KEY_PREFIX: str = "hecate:state:"  # Redis key prefix for multi-app isolation

    # EventStore backend selection (eventstore-pg-wiring change)
    EVENT_STORE_BACKEND: str = "memory"  # "memory" | "postgres"
    EVENT_STORE_PG_TABLE: str = "events"  # PG table name (operator-customizable)

    # Durable-execution seam binding (step6 platform track). "stub" binds the
    # Phase 0 InMemory doubles (dev/tests); "postgres" binds the durable core
    # SQL store across all three seams (requires the psycopg driver).
    HECATE_DURABLE_BACKEND: str = "stub"

    # In-process durable dispatch worker (step6 worker change). "on" starts
    # the worker + outbox relay with the application lifespan when the
    # backend is "postgres"; "off" disables them (e.g. a dedicated worker
    # process runs ``python -m hecate_durable.worker`` instead). The stub
    # binding never starts a loop — dispatch happens inline per submission.
    HECATE_DURABLE_WORKER: str = "on"

    # Memory provider backend (hecate.memory_providers entry point, PR2.2).
    # Names: "builtin" (hecate-memory shipped in-process) or any third-party
    # entry registered by an installed package. Unknown / failing factory
    # degrades to "no memory backend" rather than raising.
    MEMORY_PROVIDER: str = "builtin"

    # Agent memory tools (agent-memory-tools change). All three default off;
    # the off paths are byte-identical to the pre-change behavior.
    # MEMORY_TOOLS_ENABLED: seed and allow the memory_* / conversation_search
    # built-in tools.
    MEMORY_TOOLS_ENABLED: bool = False
    # RECALL_INDEXING_ENABLED: index user/assistant messages into the recall
    # storage at turn commit (metadata table + Qdrant hecate_recall).
    RECALL_INDEXING_ENABLED: bool = False
    # REFLECTION_ENABLED: master switch for the Task Memory stack — when
    # off, the builtin provider omits CAP_TASK_MEMORY /
    # CAP_CROSS_THREAD / CAP_END_EPISODE / CAP_ESCALATE_FAILURE from
    # ``capabilities()`` and the sync_turn path skips episode_record.
    # Off paths are byte-identical to the pre-change behavior.
    REFLECTION_ENABLED: bool = False
    # REFLECTION_LLM_MODEL: model routed for reflection LLM calls.
    # Defaults to ``flash`` for cost — reflection is structured-output,
    # short-form text; a flagship model is overkill. Override via env
    # when the workload demands it.
    REFLECTION_LLM_MODEL: str = "flash"
    # REFLECTION_MAX_LLM_CALLS_PER_RUN: per-unit-run cap. ReflectionEngine
    # surfaces ``degraded=True`` once the ceiling is hit, mirroring
    # consolidation's budget exhaustion path.
    REFLECTION_MAX_LLM_CALLS_PER_RUN: int = 6
    # REFLECTION_MAX_MUTATIONS_PER_RUN: per-unit-run cap on rows
    # adopted (additions + updates combined).
    REFLECTION_MAX_MUTATIONS_PER_RUN: int = 30
    # MEMORY_PREFETCH_ENABLED: inject a memory context block before each LLM
    # call via the ContextProcessorChain memory prefetch processor.
    MEMORY_PREFETCH_ENABLED: bool = False
    # Recall search tuning: results below this relevance score (or an empty
    # page) are flagged low_signal and drive the retrieval escalation hint.
    RECALL_LOW_SIGNAL_THRESHOLD: float = 0.35
    # Recall indexer catch-up poll interval (seconds); 0 disables the poll
    # (turn-commit callbacks still index).
    RECALL_INDEX_POLL_INTERVAL_SECONDS: int = 60
    # Recall retention TTL in days; 0 = keep indefinitely (the recall layer
    # outlives event retention by design; conversation deletion cascades).
    RECALL_TTL_DAYS: int = 0
    # Prefetch injection budget (entries and approximate tokens per call).
    MEMORY_PREFETCH_MAX_ENTRIES: int = 5
    MEMORY_PREFETCH_MAX_TOKENS: int = 500

    # Sleep-time memory consolidation (memory-consolidation change). All
    # consolidation knobs default to the safe/off posture; enabling requires
    # explicit configuration.
    # CONSOLIDATION_ENABLED: master switch for the consolidation trigger bus
    # (cron schedule + idle sweep + pressure-flag priority) and engine.
    CONSOLIDATION_ENABLED: bool = False
    # Cron expression for the fixed_interval trigger (5-field, UTC).
    CONSOLIDATION_SCHEDULE: str = "0 2 * * *"
    # Idle sweep: how often (seconds) to scan for quiet units with new
    # transcripts; 0 disables the idle trigger (cron still runs).
    CONSOLIDATION_IDLE_CHECK_INTERVAL_SECONDS: int = 300
    # Idle sweep: a unit counts as quiet when its last recall row is at
    # least this many seconds old.
    CONSOLIDATION_IDLE_QUIET_SECONDS: int = 1800
    # Per-run budget caps: LLM invocations and memory mutations. A run that
    # hits either cap stops cleanly; remaining candidates wait for the next
    # window.
    CONSOLIDATION_MAX_LLM_CALLS_PER_RUN: int = 10
    CONSOLIDATION_MAX_MUTATIONS_PER_RUN: int = 50
    # Cosine similarity above which a candidate is treated as a near-
    # duplicate of an existing memory (drives UPDATE/SUPERSEDE vs ADD).
    CONSOLIDATION_SIMILARITY_THRESHOLD: float = 0.85
    # MEMORY_PRESSURE_NUDGE_ENABLED: inject the memory pressure alert hint
    # (usage numbers + persist-to-memory directive) into the projection when
    # usage crosses MEMORY_PRESSURE_NUDGE_THRESHOLD, and mark the session's
    # consolidation unit for priority processing.
    MEMORY_PRESSURE_NUDGE_ENABLED: bool = False
    MEMORY_PRESSURE_NUDGE_THRESHOLD: float = 0.9

    # Memory fusion ranking (memory-importance-fusion change). The bias layer
    # defaults off: with MEMORY_FUSION_BIAS_ENABLED=false, fact-memory ranking
    # is pure normalized relevance and the multipliers below are inert (1.0).
    MEMORY_FUSION_BIAS_ENABLED: bool = False
    # Time-decay half-lives in days, anchored on last_confirmed_at. 0 means
    # evergreen (no decay). Defaults: episodic facts fade fast, semantic
    # facts slowly, knowledge memories never (staleness is handled by
    # consolidation supersession instead).
    MEMORY_FUSION_HALFLIFE_EPISODIC_DAYS: float = 30.0
    MEMORY_FUSION_HALFLIFE_SEMANTIC_DAYS: float = 180.0
    MEMORY_FUSION_HALFLIFE_KNOWLEDGE_DAYS: float = 0.0
    # Importance multiplier bounds: importance 0.5 (the neutral default)
    # maps to 1.0x; the mapping is linear and clamped to these bounds.
    MEMORY_FUSION_IMPORTANCE_MULT_MIN: float = 0.5
    MEMORY_FUSION_IMPORTANCE_MULT_MAX: float = 1.5
    # Floor on the fused product: bias is a ranking nudge, never a filter —
    # a decayed candidate is down-weighted, not excluded.
    MEMORY_FUSION_PRODUCT_FLOOR: float = 0.3
    # L3 semantic search fetches scope-filtered candidates and scores them
    # in-process; this cap bounds the per-query candidate pool.
    MEMORY_FUSION_L3_CANDIDATE_CAP: int = 200
    # Offline consolidation value score (observability only): weighted mix of
    # confirmation freshness (half-life below, anchored on last_confirmed_at)
    # and access heat (log-compressed distinct-session count, half-life since
    # last accessed). Never drives deletion; never enters online ranking.
    MEMORY_VALUE_W_CONFIRMATION: float = 0.65
    MEMORY_VALUE_W_ACCESS: float = 0.35
    MEMORY_VALUE_HALFLIFE_CONFIRMATION_DAYS: float = 90.0
    MEMORY_VALUE_HALFLIFE_ACCESS_DAYS: float = 30.0

    # Memory lifecycle + governance (memory-lifecycle-governance change).
    # Everything defaults to the safe/off posture; enabling requires
    # explicit configuration, and an empty memory_policies table resolves
    # every scope to these platform defaults (byte-identical behavior).
    # MEMORY_FLUSH_ENABLED: register a flush window at the L2 compaction
    # boundary (the pre_compaction trigger). Registration is a lightweight
    # synchronous row insert; failure only logs a warning and compaction
    # proceeds. Extraction is asynchronous via the consolidation trigger
    # bus (at-least-once, watermark-idempotent, failure = alert only).
    MEMORY_FLUSH_ENABLED: bool = False
    # MEMORY_LIFECYCLE_ENABLED: master switch for the lifecycle sweeper
    # (layer TTL expiry, capacity eviction, promotion gate). Off = nothing
    # is ever archived by TTL/capacity and no promotion runs.
    MEMORY_LIFECYCLE_ENABLED: bool = False
    # Cron expression for the lifecycle sweeper pass (5-field, UTC).
    MEMORY_LIFECYCLE_SWEEP_SCHEDULE: str = "30 3 * * *"
    # Platform-default layer TTLs in days (0 = never expires). Policy
    # objects may override downward or up to the hard cap below.
    MEMORY_TTL_L3_EPISODIC_DAYS: int = 365
    MEMORY_TTL_L3_SEMANTIC_DAYS: int = 0
    MEMORY_TTL_L4_DAYS: int = 0
    # Platform-default capacity caps (0 = unlimited). Policy objects may
    # set their own, clamped to MEMORY_POLICY_MAX_CAPACITY.
    MEMORY_CAPACITY_L3: int = 0
    MEMORY_CAPACITY_L4: int = 0
    # Eviction guardrails: per-sweep archive budget and the protection
    # window (memories confirmed/hit within it are never evicted).
    MEMORY_LIFECYCLE_EVICTION_BUDGET_PER_SWEEP: int = 200
    MEMORY_LIFECYCLE_PROTECTION_WINDOW_DAYS: int = 7
    # Promotion gate defaults (off — requires explicit policy enablement;
    # thresholds below apply when a policy turns promotion on).
    MEMORY_PROMOTION_SCORE_THRESHOLD: float = 0.6
    MEMORY_PROMOTION_MIN_HITS: int = 3
    MEMORY_PROMOTION_MIN_AGE_DAYS: int = 7
    # Hard caps clamping every numeric policy field (agent/workspace
    # policies may not exceed these even when platform defaults do).
    MEMORY_POLICY_MAX_TTL_DAYS: int = 3650
    MEMORY_POLICY_MAX_CAPACITY: int = 1000000
    MEMORY_POLICY_MAX_EVICTION_BUDGET: int = 2000
    MEMORY_POLICY_MAX_LLM_CALLS_PER_RUN: int = 50
    MEMORY_POLICY_MAX_MUTATIONS_PER_RUN: int = 500

    # LLM gateway backend (hecate.llm_providers entry point, phase-4
    # follow-ups). Names: "litellm" (hecate-llm shipped in-process, default)
    # or any third-party gateway implementing the LLMGateway Protocol.
    # Unknown / failing factory degrades to the litellm singleton rather
    # than raising.
    LLM_PROVIDER: str = "litellm"

    # Channel providers to activate (hecate.channel_providers entry point,
    # PR5a). Multi-select — channels are inherently multi-instance (Feishu
    # + Slack side by side). Each named entry's zero-arg factory reads its
    # own HECATE_IM_* env vars; unconfigured (None) or raising factories
    # are skipped without blocking boot.
    CHANNEL_PROVIDERS: tuple[str, ...] = ("feishu", "slack")

    # Slack event observation (P-C phase 1) — a default-off, observe-only
    # entry point for one signed Slack event source. All bindings are
    # server-side configuration: the dedicated app's signing secret, the
    # one allowed app/team/channel, and the Hecate workspace the evidence
    # belongs to. The entry never dispatches tasks and never touches the
    # IM message bus; it only writes the observation ledger. See
    # docs/how-to/observe-slack-events.md.
    SLACK_EVENT_OBSERVATION_ENABLED: bool = False
    SLACK_EVENT_OBSERVATION_SIGNING_SECRET: SecretStr = SecretStr("")
    SLACK_EVENT_OBSERVATION_APP_ID: str = ""
    SLACK_EVENT_OBSERVATION_TEAM_ID: str = ""
    SLACK_EVENT_OBSERVATION_CHANNEL_ID: str = ""
    SLACK_EVENT_OBSERVATION_WORKSPACE_ID: str = ""
    # Refusal counters saturate per reason and time window.
    SLACK_EVENT_OBSERVATION_RETENTION_DAYS: Annotated[int, Field(ge=1, le=3650)] = 30
    SLACK_EVENT_OBSERVATION_REJECT_LOG_LIMIT: Annotated[int, Field(ge=0, le=1_000_000)] = 500
    SLACK_EVENT_OBSERVATION_REJECT_LOG_WINDOW_SECONDS: Annotated[int, Field(ge=60, le=86400)] = 3600
    SLACK_EVENT_OBSERVATION_MAX_BODY_BYTES: Annotated[int, Field(ge=1, le=1_048_576)] = 65536

    VECTOR_STORE_TYPE: str = "qdrant"
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str = ""
    # Embedding provider for the knowledge RAG stack. "local" runs BGE-M3
    # in-process (FlagEmbedding); "openai_compatible" calls an OpenAI-style
    # /embeddings endpoint via litellm (Zhipu, OpenAI, ...), which avoids
    # shipping the ~2GB local model for self-hosted deployments.
    EMBEDDING_PROVIDER: str = "local"
    EMBEDDING_API_BASE: str = ""
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_MODEL: str = ""
    EMBEDDING_DIMENSIONS: int = 1024
    CHROMA_PERSIST_DIR: str = "./data/chroma"
    MILVUS_URI: str = "http://localhost:19530"
    MILVUS_TOKEN: str = ""
    WEAVIATE_URL: str = "http://localhost:8080"
    WEAVIATE_GRPC_HOST: str = "localhost:50051"
    WEAVIATE_API_KEY: str = ""

    MINIO_URL: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = ""
    MINIO_SECRET_KEY: str = ""
    MINIO_BUCKET: str = "hecate"

    HECATE_API_KEYS: str = ""
    # Platform Admin bootstrap (deploy-time config) — gates platform-level
    # operations (backup/restore, system API key minting). Both lists empty
    # means no platform admin exists (fail-closed). DB-issued system-scope
    # API keys do NOT satisfy this gate; the DB identity pipeline (11.16/11.17)
    # will supersede this bootstrap.
    PLATFORM_ADMIN_API_KEYS: str = ""
    PLATFORM_ADMIN_EMAILS: str = ""
    JWT_SECRET: str = ""
    LLM_GUARD_ENABLED: bool = True
    RATE_LIMIT_RPM: int = 60
    SHUTDOWN_DRAIN_TIMEOUT: int = 30

    MCP_SERVER_ENABLED: bool = False
    MCP_SERVER_HOST: str = "0.0.0.0"  # noqa: S104
    MCP_SERVER_PORT: int = 8000
    MCP_AUTH_TYPE: str = "api_key"
    MCP_TRANSPORT: str = "http"
    MCP_CLIENT_TIMEOUT: int = 30
    MCP_POOL_MIN_SIZE: int = 1
    MCP_POOL_MAX_SIZE: int = 5
    MCP_BORROW_TIMEOUT: int = 5
    MCP_HEALTH_CHECK_INTERVAL: int = 30
    MCP_RECONNECT_MAX_RETRIES: int = 5
    MCP_RECONNECT_BASE_DELAY: float = 1.0
    MCP_RECONNECT_MAX_DELAY: float = 60.0
    MCP_REQUEST_TIMEOUT: int = 30
    MCP_TOOL_CACHE_TTL: int = 300
    MCP_CIRCUIT_BREAKER_THRESHOLD: int = 5
    MCP_CIRCUIT_BREAKER_RECOVERY_TIMEOUT: int = 30
    # MCP Gateway (5.4a) — federated tool catalog on /mcp
    GATEWAY_ENABLED: bool = False
    # Workspace -> approved API key id -> managed device certificate SHA-256 pins.
    GATEWAY_MANAGED_CLIENTS: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    # Workspace -> exact tool names. Unlisted actions stay server-side.
    GATEWAY_MANAGED_TOOLS: dict[str, list[str]] = Field(default_factory=dict)
    GATEWAY_NARROW_TOOLS: dict[str, list[str]] = Field(default_factory=dict)
    GATEWAY_RESOURCE_GRANTS: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)

    TOOL_CACHE_ENABLED: bool = True
    TOOL_CACHE_DEFAULT_TTL: int = 300
    TOOL_CACHE_MAX_ENTRIES: int = 10000
    TOOL_CACHE_SESSION_SCOPED: bool = True

    HOOK_SHELL_ENABLED: bool = False
    HOOK_SHELL_TIMEOUT: int = 30

    AGENT_ENV_ENABLED: bool = True
    AGENT_ENV_TTL: int = 86400
    AGENT_ENV_BACKEND: str = "local"  # "local" or "docker"

    DOCKER_AGENT_IMAGE: str = "python:3.12-slim"
    DOCKER_RUNTIME: str = "runc"  # "runc" (namespace) or "runsc" (gVisor user-space kernel)
    DOCKER_NETWORK_MODE: str = "none"  # Docker network mode: "none", "bridge", "host"
    DOCKER_WARM_POOL_SIZE: int = 10
    DOCKER_WARM_POOL_IDLE_TIMEOUT: int = 3600

    # Environment Security (5.9 P0): network egress, audit pipeline, credential
    # scoping, and sandbox enforcement. All default to backward-compatible values.
    AGENT_ENV_NETWORK_POLICY: str = "deny_all"  # "allow_all" or "deny_all"
    AGENT_ENV_DECISION_ENABLED: bool = True
    AGENT_ENV_DECISION_RETENTION_DAYS: int = 30
    AGENT_ENV_DECISION_BATCH_SIZE: int = 50
    AGENT_ENV_DECISION_FLUSH_INTERVAL: float = 5.0
    AGENT_ENV_CREDENTIAL_SCOPING: bool = False
    AGENT_ENV_SANDBOX_ENFORCEMENT: bool = False

    # Lifecycle maintenance jobs (13.9a-d): compliance checker and
    # garbage collector run by the maintenance scheduler (MetaAgentScheduler
    # in ``ops/maintenance/``) in the app lifespan. Default off — opt-in
    # per deployment. The legacy meta-agent suite (drift detector, skill
    # self-evolution) was retired in M1-T1.
    META_AGENTS_ENABLED: bool = False
    META_AGENTS_INTERVAL_SECONDS: int = 3600

    # Skill progressive disclosure (1.3.6f): L1 catalog in the system prompt,
    # L2 full instructions via the load_skill tool. False restores the legacy
    # inject-all-skills behaviour (rollout escape hatch).
    SKILL_PROGRESSIVE_DISCLOSURE: bool = True

    # Skill provider registry (5.9-enh): platform-level source allowlist for
    # elevated trust tiers. Patterns match the skill's package origin (the
    # `origin` column, e.g. a git URL prefix); only platform operators may set
    # this — workspace admins cannot elevate arbitrary sources to
    # official/trusted through workspace APIs. Empty = only bundled skills
    # are official. Real scanning lands with 5.13a.
    SKILL_TRUSTED_SOURCE_PATTERNS: list[str] = []

    # Skill auto-detection (5.9c): master switch for skill discovery. When
    # False, agents see only their bound + auto_load skills (pre-5.9c
    # behaviour). When True, workspaces may still opt in via the
    # `skill_discovery.enabled` workspace setting, and agents may opt out via
    # `AgentModel.skill_discovery_enabled` — the layers only narrow, never
    # widen. Default False so upgrades are behaviour-neutral.
    SKILL_DISCOVERY_ENABLED: bool = False

    # Online evaluation scoring (7.2c): always-on LLM-as-Judge sampling of
    # production traces. Metered LLM cost — keep off until a workspace opts in.
    EVALUATION_ONLINE_SCORING_ENABLED: bool = False
    EVALUATION_ONLINE_POLL_INTERVAL_SECONDS: float = 30.0

    # SIEM Export Pipeline (8.7): security event export to external SIEM.
    SIEM_ENABLED: bool = False
    SIEM_EXPORTERS: str = ""  # comma-separated: "webhook,syslog,ocsf"
    SIEM_FILTER_EVENT_TYPES: str = ""  # comma-separated: "api,tool_policy,anomaly"
    SIEM_MIN_SEVERITY: str = "info"  # info | low | medium | high | critical
    SIEM_BATCH_SIZE: int = 50
    SIEM_FLUSH_INTERVAL: float = 5.0
    # Webhook exporter
    SIEM_WEBHOOK_URL: str = ""
    SIEM_WEBHOOK_TOKEN: str = ""
    SIEM_WEBHOOK_FORMAT: str = "json"  # "json" or "splunk_hec"
    SIEM_WEBHOOK_HEADERS: str = ""  # JSON string of extra headers
    # Syslog exporter
    SIEM_SYSLOG_HOST: str = "localhost"
    SIEM_SYSLOG_PORT: int = 514
    SIEM_SYSLOG_PROTOCOL: str = "tcp"  # "tcp" or "udp"
    SIEM_SYSLOG_TLS: bool = False
    SIEM_SYSLOG_FACILITY: int = 4  # security/authorization
    # Security Finding retention
    SECURITY_FINDING_RETENTION_DAYS: int = 90

    # Context Offloading (1.3.15b): overflow messages are written to the
    # AgentEnvironment filesystem instead of being discarded by compression.
    CONTEXT_OFFLOAD_ENABLED: bool = True
    CONTEXT_OFFLOAD_THRESHOLD_TOKENS: int = 6000

    # Sandbox Environment Mount (1.3.15c): mount agent environment into sandbox
    # containers at /mnt/env. Mode "rw" (default) allows sandbox to write output
    # files; "ro" restricts to read-only.
    SANDBOX_MOUNT_MODE: str = "rw"

    # Sandbox Container Pool (9.4d): pre-warmed Docker container pool for sandboxed
    # tool execution. Disabled by default; opt-in via SANDBOX_POOL_ENABLED=true.
    SANDBOX_POOL_ENABLED: bool = False
    SANDBOX_POOL_SIZE: int = 3
    SANDBOX_MAX_USES: int = 50
    SANDBOX_POOL_IDLE_TIMEOUT: int = 300  # seconds before trimming excess idle containers
    SANDBOX_POOL_ACQUIRE_TIMEOUT: int = 30  # seconds to wait when pool exhausted (wait strategy)
    SANDBOX_POOL_BUSY_TTL: int = 1800  # seconds before force-releasing stale in_use containers
    SANDBOX_POOL_EXHAUSTION_STRATEGY: str = "wait"  # "wait" or "temporary"

    TEMPORAL_SERVER_URL: str = "localhost:7233"
    TEMPORAL_TASK_QUEUE: str = "hecate-workers"
    TEMPORAL_HEARTBEAT_TIMEOUT: int = 30
    TEMPORAL_START_TO_CLOSE_TIMEOUT: int = 300

    FERNET_KEY: str = ""

    # Outbound DLP Engine (4.x) — gate egress content for PII / secrets.
    DLP_ENABLED: bool = True
    DLP_STREAM_ENABLED: bool = True
    DLP_STREAM_BUFFER_SIZE: int = 300
    DLP_STREAM_OVERLAP: int = 10
    DLP_STREAM_FINAL_SCAN: bool = True
    DLP_STREAM_MASK_CORRECTION: bool = False
    # Entity suppressions: comma-separated entity_type names skipped by
    # the DLP scanner (e.g. "EMAIL,PHONE" for orgs that intentionally
    # allow outbound PII).
    DLP_DISABLED_ENTITIES: str = ""
    # When true, the input security hook delegates secrets detection to
    # the DLP scanner (boundary 1). Falls back to llm_guard_scanner
    # when the DLP scanner is not configured.
    DLP_INPUT_HOOK_ENABLED: bool = True
    DLP_OUTPUT_HOOK_ENABLED: bool = True
    DLP_TOOL_RESULT_HOOK_ENABLED: bool = True
    DLP_MCP_RESPONSE_FILTER_ENABLED: bool = True

    PLUGINS_DIR: str = "./plugins"
    HOT_RELOAD: bool = False
    # Module-name prefixes permitted for runtime-loaded `python:` plugin entries
    # under self-hosted deployment. Effective only when SAAS_MODE=false;
    # ignored in SaaS mode (non-first-party entries are rejected outright).
    # Segment-boundary matched: `mycompany.` matches `mycompany.tools.x`
    # but not `mycompanyevil.x`. ADR-029 — runtime-installed artifacts
    # are never T0; this allowlist is the documented self-hosted exception.
    PLUGIN_PYTHON_ENTRY_ALLOWLIST: list[str] = []

    # Agent Plugins 1.0 ingestion (feature 5.5c) — go-live gate satisfied by
    # content scanning (5.13a): defaults on, doubles as the emergency
    # kill-switch.
    AGENT_PLUGINS_INGESTION_ENABLED: bool = True
    # Users allowed to install packages containing stdio MCP entries
    # (platform-level installs). Empty list means nobody may install stdio.
    PLATFORM_PLUGIN_INSTALLERS: list[str] = []
    # Allowed launcher commands for stdio MCP subprocesses (sandboxed).
    AGENT_PLUGIN_STDIO_COMMAND_ALLOWLIST: list[str] = ["npx", "uvx"]
    # Size caps for materialized package snapshots (MB).
    AGENT_PLUGIN_MAX_PACKAGE_MB: int = 100
    AGENT_PLUGIN_MAX_WORKSPACE_MB: int = 500
    # Plugin content scanning (feature 5.13a): severity threshold for the
    # block verdict ("high" | "medium"); findings below it warn.
    AGENT_PLUGIN_SCAN_BLOCK_AT: str = "high"
    # Per-file text scan cap (MB) — oversized text produces a finding
    # instead of being silently skipped.
    AGENT_PLUGIN_SCAN_FILE_CAP_MB: int = 1
    # Container image for sandboxed stdio MCP execution (needs Node+Python).
    AGENT_PLUGIN_RUNNER_IMAGE: str = "hecate-plugin-runner:latest"
    # SaaS deployment mode: stdio MCP entries are skipped with a warning.
    SAAS_MODE: bool = False

    WORKSPACE_ROOT: str = "./workspace"
    SEARCH_PROVIDER: str = "duckduckgo"
    SEARCH_API_KEY: str = ""

    TRACING_ENABLED: bool = True
    TRACE_DB_EXPORT_ENABLED: bool = True
    TRACE_DB_QUEUE_MAX_SIZE: int = 10000
    TRACE_DB_FLUSH_INTERVAL: int = 5  # seconds between TraceModel flush cycles

    # OTLP export (PR3a). Endpoint uses OTel HTTP/protobuf convention
    # (e.g. "http://collector:4318/v1/traces"). Empty = no OTLP export;
    # spans still go to the console exporter in dev and the DB bridge.
    # Headers use the OTel comma-separated "k1=v1,k2=v2" format.
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    OTEL_EXPORTER_OTLP_HEADERS: str = ""

    # Agent health monitoring thresholds
    AGENT_HEALTH_ERROR_RATE_WARNING: float = 0.05
    AGENT_HEALTH_ERROR_RATE_CRITICAL: float = 0.15
    AGENT_HEALTH_LATENCY_WARNING_MS: int = 10000
    AGENT_HEALTH_LATENCY_CRITICAL_MS: int = 30000
    AGENT_HEALTH_SCORE_WEIGHTS: dict = {"error_rate": 0.5, "latency": 0.3, "activity": 0.2}

    # Conversation quality scoring
    CONVERSATION_QUALITY_SCORING_ENABLED: bool = True
    CONVERSATION_QUALITY_SAMPLING_RATE: float = 1.0  # 1.0 = 100% of conversations scored
    CONVERSATION_QUALITY_JUDGE_MODEL: str = "gpt-4o-mini"

    # Conversation topic clustering
    CONVERSATION_CLUSTERING_ENABLED: bool = True
    CONVERSATION_CLUSTERING_MIN_CLUSTER_SIZE: int = 10
    CONVERSATION_CLUSTERING_SIMILARITY_THRESHOLD: float = 0.5  # below this → unclassified
    CONVERSATION_CLUSTERING_CONFIRMATION_THRESHOLD: float = 0.8  # above this → direct assign

    METRICS_STORE_TYPE: str = "in_memory"  # "in_memory" | "timescale"
    METRICS_PUSH_INTERVAL: int = 5  # seconds between WebSocket metric pushes
    MAX_METRICS_BUFFER_SIZE: int = 100000  # max entries per InMemory ring buffer

    # Alerting configuration
    ALERT_ENABLED: bool = True
    ALERT_EVAL_INTERVAL: int = 60  # seconds between alert evaluation cycles
    ALERT_SMTP_HOST: str = ""
    ALERT_SMTP_PORT: int = 587
    ALERT_SMTP_USER: str = ""
    ALERT_SMTP_PASSWORD: str = ""
    ALERT_SMTP_FROM: str = "alerts@hecate.local"

    # Execution governance (step7 local slice): audit (default) records every
    # judgment and leaves approval enforcement to the legacy path; enforced
    # makes the governance decision authoritative; off is the rollback switch.
    # The safety floor applies in all modes.
    GOVERNANCE_MODE: str = "audit"

    # Quota management configuration
    QUOTA_ENABLED: bool = True
    QUOTA_DEFAULT_WORKSPACE_RPM: int = 60
    QUOTA_CACHE_TTL: int = 60

    # Audit configuration
    AUDIT_ENABLED: bool = True
    AUDIT_BATCH_SIZE: int = 50
    AUDIT_FLUSH_INTERVAL_SECONDS: float = 2.0
    AUDIT_QUEUE_MAX_SIZE: int = 10000
    AUDIT_RETENTION_DAYS: int = 90
    AUDIT_ARCHIVE_ENABLED: bool = False
    AUDIT_ARCHIVE_STORAGE: str = "minio"
    AUDIT_ARCHIVE_PATH: str = "audit-archives"
    AUDIT_ARCHIVE_BUCKET: str = "hecate-audit-archive"

    # Skill package storage (M1-T3 / B): controlled bucket for immutable
    # published skill-version package bodies, addressed through the
    # ``skill-packages`` logical storage name.
    SKILL_PACKAGES_BUCKET: str = "hecate-skill-packages"

    # Prompt management
    PROTECTED_PROMPT_LABELS: list[str] = ["production"]

    # SSO / OIDC configuration
    SSO_OIDC_CLIENT_ID: str = ""
    SSO_OIDC_CLIENT_SECRET: str = ""
    SSO_OIDC_DISCOVERY_URL: str = ""
    SSO_OIDC_SCOPE: str = "openid profile email"

    # SSO / SAML configuration
    SSO_SAML_SP_ENTITY_ID: str = ""
    SSO_SAML_SP_ACS_URL: str = ""
    SSO_SAML_IDP_ENTITY_ID: str = ""
    SSO_SAML_IDP_SSO_URL: str = ""
    SSO_SAML_IDP_X509_CERT: str = ""

    # SSO / LDAP configuration
    SSO_LDAP_SERVER_URL: str = ""
    SSO_LDAP_BASE_DN: str = ""
    SSO_LDAP_BIND_DN: str = ""
    SSO_LDAP_BIND_PASSWORD: str = ""
    SSO_LDAP_SEARCH_FILTER: str = "(uid={})"
    SSO_LDAP_USE_SSL: bool = True

    # SCIM configuration
    SCIM_ENABLED: bool = False
    SCIM_BEARER_TOKEN: str = ""
    SCIM_ORGANIZATION_ID: UUID | None = None
    SCIM_LEGACY_BINDINGS: dict[UUID, Annotated[str, Field(min_length=1, max_length=255)]] = Field(default_factory=dict)
    SCIM_DIRECTORY_CONFIRMATION_URL: str | None = None
    SCIM_DIRECTORY_CONFIRMATION_TOKEN: SecretStr | None = None
    SCIM_EVIDENCE_MAX_AGE_SECONDS: Annotated[int, Field(gt=0)] = 900

    # Organization-scoped enterprise workload identity sources.
    AGENT_IDENTITY_PROVIDERS: dict[UUID, AgentIdentityProviderSettings] = Field(default_factory=dict)
    AGENT_IDENTITY_MAX_AGE_SECONDS: Annotated[int, Field(gt=0)] = 300

    AI_DISCLOSURE_MODE: Literal["required", "off"] = "required"

    # Router cache configuration
    ROUTER_CACHE_ENABLED: bool = True
    ROUTER_CACHE_TTL: int = 300
    ROUTER_CACHE_REDIS_URL: str = ""
    ROUTER_CACHE_FALLBACK_TO_MEMORY: bool = True
    ROUTER_COST_AWARE: bool = True
    VAULT_URL: str = ""
    VAULT_TOKEN: str = ""
    VAULT_ROLE_ID: str = ""
    VAULT_SECRET_ID: str = ""
    VAULT_MOUNT_POINT: str = "secret"
    VAULT_CACHE_TTL: int = 300
    VAULT_FALLBACK_TO_SETTINGS: bool = True

    # AWS Secrets Manager
    AWS_SECRETS_REGION: str = ""
    AWS_SECRETS_ACCESS_KEY_ID: str = ""
    AWS_SECRETS_SECRET_ACCESS_KEY: str = ""

    # Azure Key Vault
    AZURE_KEYVAULT_URL: str = ""

    # A2A Protocol configuration
    A2A_SERVER_ENABLED: bool = False
    A2A_SERVER_URL: str = "http://localhost:8000"
    A2A_AGENT_NAME: str = "Hecate Agent"
    # Workspace scope the A2A server executes agents from. The executor
    # refuses to run unless this resolves to exactly one non-deleted agent
    # in that workspace — it never falls back to a global first-agent pick
    # (cross-tenant execution risk). Per-caller agent identity is a
    # registered follow-up (step5 review).
    A2A_AGENT_WORKSPACE_ID: str = ""
    A2A_AUTH_MODE: str = "api_key"
    A2A_SIGNING_ENABLED: bool = False
    A2A_SIGNING_KEY_PATH: str = ""
    A2A_JWKS_CACHE_TTL: int = 3600
    # Client-side trust root for Agent Card signature verification: inline
    # JWKS JSON or a path to a JWKS file. Unconfigured = no verification
    # possible (requests demanding verification fail closed).
    A2A_TRUSTED_JWKS: str = ""
    A2A_TRUSTED_JWKS_PATH: str = ""

    # Chat engine convergence (B1b): when true, chat requests for agents
    # with configured tools execute through the shared assembly (Pregel:
    # unified events, receipts, checkpoints) instead of the direct tool
    # loop. Default false keeps the legacy direct loop. This is the
    # GLOBAL fallback only — per-workspace rollout goes through the
    # ``chat_tool_loop_engine_enabled`` feature flag (tenant allowlist),
    # resolved by ``hecate.execution.entry_routing``; every override
    # change writes a CHAT_ENGINE_ROLLOUT_CHANGED audit record, and an
    # existing session keeps its recorded path (session affinity).
    # Flipping the global default requires G3 evidence for every entry
    # and the consistency regression suite passing in staging.
    CHAT_TOOL_LOOP_ENGINE_ENABLED: bool = False

    # Deep Agents harness migration (M2-T1c): server-controlled switch that
    # routes NEW autonomous executions (durable controller tasks and
    # tool-driven interactive entries) through the Deep Agents execution
    # backend. Default false keeps the AgentController paths. This is the
    # GLOBAL fallback only — per-workspace rollout goes through the
    # ``deepagents_harness_enabled`` feature flag (tenant allowlist),
    # resolved by ``hecate.core.composition.harness``. In-flight runs keep
    # their frozen binding; a task that already committed decisions is never
    # silently switched, and production cutover still requires the
    # evolution plan's acceptance gates.
    DEEPAGENTS_HARNESS_ENABLED: bool = False

    COST_ANOMALY_THRESHOLD: float = 2.5
    COST_ROLLING_WINDOW_DAYS: int = 30
    COST_DEFAULT_POLICY: str = "alert"

    # Data Backup & Recovery (13.5): full system backup with per-tenant restore.
    BACKUP_STORAGE_TYPE: str = "minio"  # "minio" or "s3"
    BACKUP_MINIO_BUCKET: str = "hecate-backups"
    BACKUP_S3_ENDPOINT: str = ""
    BACKUP_S3_BUCKET: str = ""
    BACKUP_S3_ACCESS_KEY: str = ""
    BACKUP_S3_SECRET_KEY: str = ""
    BACKUP_S3_REGION: str = "us-east-1"
    BACKUP_SCHEDULE_ENABLED: bool = False
    BACKUP_SCHEDULE_CRON: str = "0 2 * * *"  # daily at 02:00
    BACKUP_RETENTION_HOURLY: int = 24
    BACKUP_RETENTION_DAILY: int = 14
    BACKUP_RETENTION_MONTHLY: int = 12
    BACKUP_VERIFY_ENABLED: bool = False
    BACKUP_VERIFY_SCHEDULE: str = "0 4 * * 0"  # weekly Sunday 04:00
    BACKUP_PG_DUMP_JOBS: int = 1  # parallel jobs for pg_restore

    @property
    def a2a_trusted_jwks_map(self) -> dict[str, dict[str, Any]] | None:
        """Parse the trusted Agent Card verification keys into a kid→JWK map.

        Reads ``A2A_TRUSTED_JWKS`` (inline JWKS JSON) or
        ``A2A_TRUSTED_JWKS_PATH`` (JWKS file), whichever is configured.
        Returns None when neither is set — verification must then fail
        closed rather than silently trusting everything.
        """
        import json
        from pathlib import Path

        raw: str | None = None
        if self.A2A_TRUSTED_JWKS.strip():
            raw = self.A2A_TRUSTED_JWKS
        elif self.A2A_TRUSTED_JWKS_PATH.strip():
            path = Path(self.A2A_TRUSTED_JWKS_PATH)
            if not path.is_file():
                raise ValueError(f"A2A_TRUSTED_JWKS_PATH does not exist: {path}")
            raw = path.read_text(encoding="utf-8")
        if raw is None:
            return None

        jwks = json.loads(raw)
        keys = jwks.get("keys") if isinstance(jwks, dict) else None
        if not isinstance(keys, list):
            raise ValueError("A2A trusted JWKS must be a JWKS document with a 'keys' array")
        return {key["kid"]: key for key in keys if isinstance(key, dict) and key.get("kid")}

    @property
    def api_keys_list(self) -> list[str]:
        """Split the comma-separated ``HECATE_API_KEYS`` string into a list."""
        return [k.strip() for k in self.HECATE_API_KEYS.split(",") if k.strip()]

    @property
    def platform_admin_api_keys_list(self) -> list[str]:
        """Split the comma-separated ``PLATFORM_ADMIN_API_KEYS`` string into a list."""
        return [k.strip() for k in self.PLATFORM_ADMIN_API_KEYS.split(",") if k.strip()]

    @property
    def platform_admin_emails_list(self) -> list[str]:
        """Split the comma-separated ``PLATFORM_ADMIN_EMAILS`` string into a list."""
        return [e.strip().lower() for e in self.PLATFORM_ADMIN_EMAILS.split(",") if e.strip()]


# Bridge .env into os.environ before Settings instantiation so the Settings
# object and third-party SDKs (LiteLLM) observe the same credential values.
bridge_dotenv_to_environ()

settings = Settings()
