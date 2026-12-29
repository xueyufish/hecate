"""Application composition — the wiring layer of FastAPI startup.

This module owns every piece of state that the FastAPI app needs
before it can serve a single request. Each helper is a small
function that does one thing; the ``compose_application`` function
calls them in dependency order.

The split between this module and ``main.py`` is:

- ``wiring.py`` owns **what** gets initialised (the dependencies,
  the singletons, the lifecycle hooks).
- ``main.py`` owns **how** the FastAPI app is configured (routes,
  middleware, exception handlers) and the lifespan itself; it
  delegates the assembly work to ``wiring.py``.

History
-------

Phase R-MVP and the six Phase R-complete domain moves (PR-A through
PR-C, PR-D.1) left ``main.py``'s lifespan with 11 inline assembly
blocks totalling ~150 lines. PR-E.1 pulls those blocks out into
this module — the FastAPI app's lifespan shrinks to a single call,
and future assembly changes (e.g. a new workspace wheel adding a
singleton) live next to the rest of the composition glue instead
of in main.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Individual assembly blocks. Each function does one piece of setup and
# (optionally) records state on ``app.state`` or returns handles the lifespan
# shutdown path needs.
# ---------------------------------------------------------------------------


async def seed_builtin_tools() -> None:
    """Seed the registry with the built-in tool definitions."""
    from hecate.core.database import async_session_factory
    from hecate.tools.tool.registry import seed_builtin_tools as _seed

    async with async_session_factory() as session:
        try:
            await _seed(session)
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("Built-in tool seed failed; continuing")


def register_secret_providers() -> None:
    """Register hecate-enterprise vault backend implementations.

    Lazy-imported so that self-hosted installs (no hecate-enterprise
    wheel) still boot cleanly. The historical ``register_secret_providers``
    function in hecate-enterprise does the actual entry-point wiring.
    """
    try:
        from hecate_enterprise.vault.registration import (
            register_secret_providers as _register,
        )

        _register()
    except ImportError:
        logger.debug("hecate-enterprise not installed; skipping secret-provider registration")


def attach_state_stores(app: FastAPI) -> None:
    """Construct process-wide EventStore and SessionStateStore singletons."""
    from hecate.core.composition.entry_assembly import (
        register_shared_event_store,
        register_shared_registry_session_factory,
        register_shared_session_state_store,
    )
    from hecate.core.config import settings
    from hecate.core.database import async_session_factory
    from hecate.core.feature_flags.redis_cache import FeatureFlagCache
    from hecate.studio.event_state import create_event_store
    from hecate.studio.session_state import create_session_state_store

    app.state.event_store = create_event_store(settings)
    app.state.session_state_store = create_session_state_store(settings)
    # Entry executions outside request context (MCP, IM, A2A, schedulers)
    # resolve their stores through entry_assembly; register the lifespan
    # instances so every entry shares exactly one store per process.
    register_shared_event_store(app.state.event_store)
    register_shared_session_state_store(app.state.session_state_store)
    # Registry writes (Task/Run registration, terminal projections) commit
    # independently of any request transaction so an executed run keeps its
    # platform record even when the caller's transaction rolls back.
    register_shared_registry_session_factory(async_session_factory)
    redis_client = None
    if settings.SESSION_STATE_STORE_BACKEND == "redis" and settings.SESSION_STATE_REDIS_URL:
        from redis.asyncio import Redis

        redis_client = Redis.from_url(settings.SESSION_STATE_REDIS_URL)
    app.state.feature_flag_cache = FeatureFlagCache(redis_client)
    logger.info("EventStore backend=%s", settings.EVENT_STORE_BACKEND)
    logger.info("SessionStateStore backend=%s", settings.SESSION_STATE_STORE_BACKEND)


def attach_dlp_scanner(app: FastAPI) -> None:
    """Build the base DLP scanner and attach it to ``app.state``.

    The base scanner is the fast in-memory fallback for callers that
    don't need DB-backed config; per-request DB-backed rules are
    layered on by DLPService at request time.
    """
    from hecate_governance.dlp.policy import DLPPolicyResolver
    from hecate_governance.dlp.recognizer import DLPRecognizerRegistry
    from hecate_governance.dlp.recognizers.regex import RegexRecognizer
    from hecate_governance.dlp.scanner import DLPScanner

    from hecate.core.config import settings

    if not settings.DLP_ENABLED:
        app.state.dlp_scanner = None
        logger.info("DLP engine disabled (DLP_ENABLED=false)")
        return

    base_registry = DLPRecognizerRegistry()
    base_registry.register(RegexRecognizer())
    app.state.dlp_scanner = DLPScanner(base_registry, policy=DLPPolicyResolver(rules=[]))
    logger.info(
        "DLP engine initialized (buffer=%d overlap=%d)",
        settings.DLP_STREAM_BUFFER_SIZE,
        settings.DLP_STREAM_OVERLAP,
    )


async def discover_plugins() -> None:
    """Discover and register plugins from the plugins directory."""
    from hecate.core.config import settings
    from hecate.core.database import async_session_factory
    from hecate.studio.plugin.service import PluginService

    try:
        async with async_session_factory() as session:
            plugin_service = PluginService(session)
            summary = await plugin_service.register_discovered_plugins(settings.PLUGINS_DIR)
            await session.commit()
            logger.info(
                "Plugin discovery: %d discovered, %d registered, %d errors",
                summary["discovered"],
                summary["registered"],
                summary["errors"],
            )
    except Exception:
        logger.exception("Plugin discovery failed")


async def replay_agent_plugin_mcp() -> None:
    """Replay MCP registrations for enabled agent plugins; remove orphan dirs."""
    from hecate.core.config import settings
    from hecate.core.database import async_session_factory
    from hecate.studio.plugin.service import PluginService

    try:
        async with async_session_factory() as session:
            plugin_service = PluginService(session)
            replayed = await plugin_service.replay_agent_plugin_mcp()
            orphans = await plugin_service.cleanup_orphan_agent_plugin_dirs(settings.PLUGINS_DIR)
            await session.commit()
            if replayed or orphans:
                logger.info(
                    "Agent Plugins maintenance: %d packages replayed, %d orphan dirs removed",
                    replayed,
                    orphans,
                )
    except Exception:
        logger.exception("Agent Plugins maintenance failed")


async def start_meta_agents(app: FastAPI) -> None:
    """Start the maintenance scheduler (compliance + garbage collector).

    The jobs live in ``hecate.ops.maintenance``; the legacy meta-agent
    suite (drift detector, skill self-evolution tick) was retired in
    M1-T1. Only the still-consumed compliance cleanup and garbage
    collection jobs remain registered.
    """
    from hecate.core.config import settings
    from hecate.core.database import async_session_factory
    from hecate.ops.maintenance.compliance_checker import ComplianceCheckerAgent
    from hecate.ops.maintenance.garbage_collector import GarbageCollectorAgent
    from hecate.ops.maintenance.scheduler import MetaAgentScheduler

    if not settings.META_AGENTS_ENABLED:
        app.state.meta_scheduler = None
        return

    try:
        interval = settings.META_AGENTS_INTERVAL_SECONDS
        gc_agent = GarbageCollectorAgent()
        compliance_agent = ComplianceCheckerAgent()

        async def _gc_tick() -> None:
            async with async_session_factory() as session:
                await gc_agent.run(session)

        scheduler = MetaAgentScheduler()
        scheduler.register("garbage_collector", _gc_tick, interval_seconds=interval)
        scheduler.register("compliance_checker", compliance_agent.run, interval_seconds=interval)

        registered = ["garbage_collector", "compliance_checker"]

        await scheduler.start()
        app.state.meta_scheduler = scheduler
        logger.info(
            "Meta-agents started (interval=%ds): %s",
            interval,
            ", ".join(registered),
        )
    except Exception:
        logger.exception("Meta-agent startup failed; continuing without meta-agents")
        app.state.meta_scheduler = None


async def register_im_channels(app: FastAPI) -> None:
    """Register IM channel adapters (Feishu, Slack) and start the message bus."""
    from hecate.channel.gateway.registration import register_channels, register_im_channels
    from hecate.channel.im.message_bus import IMMessageBus
    from hecate.core.plugin.registry import PluginRegistry

    try:
        plugin_registry = PluginRegistry()
        register_channels(plugin_registry)
        registered_im = register_im_channels(plugin_registry)
        app.state.plugin_registry = plugin_registry

        im_bus = IMMessageBus()
        # step5d: IM executions run through the platform entry service so
        # the bus shares one assembly + Task/Run correlation with the
        # HTTP/MCP chat entries.
        from hecate.core.composition.im_entry import IMEntryExecutionAdapter

        im_bus.attach_workflow_service(IMEntryExecutionAdapter())
        await im_bus.start()
        app.state.im_message_bus = im_bus
        logger.info("IM channels initialized: %d IM adapter(s) registered", registered_im)
    except Exception:
        logger.exception("IM channel initialization failed; continuing without IM support")


def start_budget_scheduler() -> None:
    """Schedule daily budget forecast snapshots."""
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger

        from hecate.core.database import async_session_factory

        scheduler = AsyncIOScheduler()

        async def _record_forecast_snapshots() -> None:
            async with async_session_factory() as session:
                from hecate_enterprise.budget.budget_service import (
                    record_all_forecast_snapshots,
                )

                await record_all_forecast_snapshots(session)

        scheduler.add_job(
            _record_forecast_snapshots,
            trigger=CronTrigger(hour=0, minute=5),
            id="budget_forecast_snapshot",
            name="Daily Budget Forecast Snapshot",
            replace_existing=True,
        )
        scheduler.start()
        logger.info("Budget forecast scheduler started (daily at 00:05 UTC)")
    except ImportError:
        logger.info("APScheduler not available — budget forecast scheduling disabled")


def configure_tracing(app: FastAPI) -> None:
    """Configure OpenTelemetry tracing (OTLP exporter when configured).

    Stores the provider on ``app.state`` so the shutdown phase can
    stop its background threads (otherwise the global tracer keeps
    recording into HecateTraceSpanProcessor's queue, which drains
    toward the production database — hangs test processes).
    """
    try:
        from hecate.ops.otel_setup import configure_tracing as _configure

        _configure(app)
    except ImportError:
        logger.warning("observability extras not installed — tracing disabled")


def start_monitoring() -> None:
    """Start the OTel-backed monitoring service (WebSocket push)."""
    from hecate.ops.api.monitoring import get_monitoring_service

    monitoring_svc = get_monitoring_service()
    monitoring_svc.start()


async def start_audit_batch_writer() -> None:
    """Start the audit log batch writer (DB bridge)."""
    from hecate.core.middleware.audit import set_audit_queue
    from hecate.ops.audit.store import AuditEvent, DatabaseAuditStore
    from hecate.ops.audit.writer import AuditBatchWriter

    audit_queue: asyncio.Queue[AuditEvent] = asyncio.Queue(maxsize=10000)
    set_audit_queue(audit_queue)
    audit_writer = AuditBatchWriter(DatabaseAuditStore(), audit_queue)
    await audit_writer.start()


async def prewarm_sandbox_pool() -> None:
    """Prewarm the sandbox container pool on startup."""
    from hecate.core.config import settings

    if not settings.SANDBOX_POOL_ENABLED:
        return
    from hecate_sandbox.sandbox import get_sandbox_pool

    sandbox_pool = get_sandbox_pool()
    if sandbox_pool:
        await sandbox_pool.prewarm()
        logger.info("Sandbox container pool prewarmed: %d containers", sandbox_pool.total_count)


def start_recall_indexer() -> None:
    """Start the recall indexer poll loop (no-op unless RECALL_INDEXING_ENABLED)."""
    try:
        from hecate_memory.memory.recall_indexer import start_recall_indexer as _start
    except ImportError:
        logger.warning("hecate-memory not installed; recall indexing unavailable")
        return
    if _start() is not None:
        logger.info("Recall indexer started")


def start_tool_decision_pipeline() -> None:
    """Wire the structured tool-decision event pipeline."""
    from hecate_runtime.decision_sink import decision_emitter

    from hecate.core.config import settings
    from hecate.ops.api.tool_decisions import set_tool_decision_service
    from hecate.ops.tool_decisions import ToolDecisionService

    if not settings.AGENT_ENV_DECISION_ENABLED:
        return
    tool_decision_svc = ToolDecisionService()
    # No await here — ToolDecisionService.start is not async; if
    # future implementations add a startup hook, this is the seam.
    decision_emitter.set_sink(tool_decision_svc)
    set_tool_decision_service(tool_decision_svc)


def start_security_findings() -> None:
    """Attach the security finding persistence service."""
    from hecate.ops.api.security_findings import set_security_finding_service
    from hecate.ops.security.findings import SecurityFindingService

    set_security_finding_service(SecurityFindingService())


async def start_siem_export(app: FastAPI) -> None:
    """Start the SIEM export pipeline when SIEM_ENABLED is set."""
    from hecate.core.config import settings
    from hecate.ops.siem.collector import (
        SecurityEventCollector,
        set_collector,
    )

    if not settings.SIEM_ENABLED:
        app.state.siem_collector = None
        return
    siem_collector = SecurityEventCollector()
    set_collector(siem_collector)
    await siem_collector.start()
    app.state.siem_collector = siem_collector
    logger.info("SIEM export pipeline started")


async def start_online_evaluation_worker(app: FastAPI) -> None:
    """Start the online evaluation scoring worker when its flag is set.

    Metered LLM cost (production-traffic sampling + LLM-as-Judge) — the
    worker stays off unless ``EVALUATION_ONLINE_SCORING_ENABLED`` is set.
    """
    from hecate.core.config import settings
    from hecate.ops.evaluation.tasks.online_worker import OnlineEvaluationWorker

    if not settings.EVALUATION_ONLINE_SCORING_ENABLED:
        app.state.online_evaluation_worker = None
        return
    worker = OnlineEvaluationWorker(
        poll_interval_seconds=settings.EVALUATION_ONLINE_POLL_INTERVAL_SECONDS,
    )
    app.state.online_evaluation_worker = worker
    await worker.start()
    logger.info("Online evaluation worker started")


# ---------------------------------------------------------------------------
# Composition — the single FastAPI lifespan entry point.
# ---------------------------------------------------------------------------


async def start_schedule_runtime(app: FastAPI) -> None:
    """Start the process's scheduler runtime under the deploy lease (M1-T2).

    Blue-green deploys run several instances against one business
    database; ``ScheduleOwnership`` elects the ONE instance that runs the
    scheduler (a held advisory lock releases when the owner dies, a
    follower takes over) and reconciles the shared schedule rows into the
    owned scheduler, so registrations from any instance take effect.
    """

    from hecate.execution.scheduling.manager import ScheduleOwnership, get_shared_schedule_manager

    manager = get_shared_schedule_manager()
    ownership = ScheduleOwnership(manager)
    app.state.schedule_manager = manager
    app.state.schedule_runtime = ownership
    app.state.schedule_runtime_task = asyncio.create_task(ownership.run())
    logger.info("Schedule runtime started (deploy-level unique consumer)")


async def stop_schedule_runtime(app: FastAPI) -> None:
    """Stop the schedule runtime: release the lease, stop the owned scheduler."""

    ownership = getattr(app.state, "schedule_runtime", None)
    task = getattr(app.state, "schedule_runtime_task", None)
    if ownership is not None:
        await ownership.stop()
    if task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await task
    app.state.schedule_runtime = None
    app.state.schedule_runtime_task = None
    app.state.schedule_manager = None


async def start_durable_worker(app: FastAPI) -> None:
    """Start the in-process durable dispatch worker + outbox relay.

    Only meaningful on the postgres binding: the stub binding dispatches
    inline per submission (no durability to reconcile). "off" keeps the
    loop out of the app process — a dedicated worker process runs
    ``python -m hecate_durable.worker`` against the same database instead.
    """

    from hecate.core.config import settings

    if getattr(settings, "HECATE_DURABLE_WORKER", "on") != "on":
        app.state.durable_worker = None
        return
    from hecate.core.composition.durable_platform import POSTGRES_BACKEND, get_durable_suite

    suite = get_durable_suite()
    if suite.backend != POSTGRES_BACKEND:
        app.state.durable_worker = None
        return
    from hecate_durable.worker import DurableWorker, OutboxRelay

    from hecate.contracts.execution.durable import TaskStateRecord
    from hecate.core.database import async_session_factory
    from hecate.execution.agent_child_wake import AgentChildRunReconciler
    from hecate.execution.approval_decision import ApprovalResumeRecovery
    from hecate.execution.approval_wait_expiration import ApprovalWaitExpirer
    from hecate.execution.event_relay import PlatformOutboxProjector
    from hecate.execution.input_wait_expiration import InputWaitExpirer
    from hecate.execution.kill_switch import KillSwitchDispatchGate
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher
    from hecate.execution.timer_wait_wake import TimerWaitWaker

    store = suite.store
    dispatcher = PlatformTaskDispatcher(store, async_session_factory)

    # The platform's named wait reconcilers, composed: the approval-wait
    # expirer converges expired waits, the decision-resume recovery
    # completes approval decisions whose resume phase never committed, the
    # input-wait expirer converges expired declared human-input waits, and
    # the timer-wait waker requeues controller tasks whose declared timed
    # wait reached its receipt-anchored deadline. All run each cycle; any
    # one failing never blocks the others.
    expirer = ApprovalWaitExpirer(store, async_session_factory)
    input_expirer = InputWaitExpirer(store, async_session_factory)
    timer_waker = TimerWaitWaker(store, async_session_factory)
    agent_child_reconciler = AgentChildRunReconciler(store, async_session_factory)

    async def _platform_wait_reconcilers() -> int:
        processed = 0
        for name, reconcile in (
            ("approval expiry", expirer.expire_once),
            ("approval decision", decision_recovery.resume_once),
            ("input expiry", input_expirer.expire_once),
            ("timer wake", timer_waker.wake_once),
            ("agent child", agent_child_reconciler.converge_once),
        ):
            try:
                processed += await reconcile()
            except Exception:
                logger.exception("platform %s reconciliation failed", name)
        return processed

    freeze_gate = KillSwitchDispatchGate(store, async_session_factory)

    async def claim_allowed(record: TaskStateRecord) -> bool:
        return await freeze_gate(record) and await dispatcher.can_claim_authority_hold(record)

    worker = DurableWorker(
        store,
        dispatcher,
        leases=store.leases,
        wait_reconciler=_platform_wait_reconcilers,
        claim_gate=claim_allowed,
    )
    decision_recovery = ApprovalResumeRecovery(store, async_session_factory, worker=worker)
    relay = OutboxRelay(
        store.session_factory,
        PlatformOutboxProjector(store, async_session_factory),
        relay_key="platform",
    )
    from hecate.channel.api.tasks import bind_worker_state

    bind_worker_state(app.state)
    app.state.durable_worker = worker
    app.state.durable_outbox_relay = relay
    app.state.durable_worker_task = asyncio.create_task(worker.run_forever())
    app.state.durable_relay_task = asyncio.create_task(relay.run_forever())
    logger.info("durable dispatch worker started (backend=postgres)")


async def stop_durable_worker(app: FastAPI) -> None:
    """Drain and stop the in-process durable worker + relay."""

    from hecate.channel.api.tasks import unbind_worker_state

    try:
        worker = getattr(app.state, "durable_worker", None)
        relay = getattr(app.state, "durable_outbox_relay", None)
        if worker is None:
            return
        worker.request_drain()
        remaining = await worker.drain()
        if relay is not None:
            relay.stop()
        for task_attr in ("durable_worker_task", "durable_relay_task"):
            task = getattr(app.state, task_attr, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if remaining:
            logger.warning("durable worker stopped with %d dispatch(es) in flight", remaining)
    finally:
        unbind_worker_state(app.state)


@asynccontextmanager
async def compose_application(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan: build the composition and tear it down on exit.

    Replaces the 150-line lifespan handler that used to live inline in
    main.py. The shutdown path mirrors startup in reverse — anything
    with a start that needs cleanup is cleaned up here in reverse order.
    """
    # Startup (dependency order: cheap singletons first, then state stores,
    # then scanners / pipelines, then scheduled tasks).
    await seed_builtin_tools()
    register_secret_providers()
    # M1-T5a: register the server-held credential values into the
    # persistence guards BEFORE any state store can persist a payload, so
    # known credentials are reference-ized in serialized and free-text
    # payloads from the first write on.
    from hecate.core.composition.credential_registry import register_server_known_credentials

    register_server_known_credentials()
    # M1-T5a S07: wire the evidence source the runtime context chain reads
    # for cited-evidence injection — rows filtered fail-closed by the
    # caller's currently granted source scopes (live per read).
    from hecate.core.composition.evidence_source import register_runtime_evidence_source

    register_runtime_evidence_source()
    attach_state_stores(app)
    from hecate.core.composition.runtime_memory_bridge import install_runtime_kernel_services

    install_runtime_kernel_services()
    attach_dlp_scanner(app)
    # Composition-root injection: the runtime's remote A2A tool needs the
    # channel domain's client types; a standalone runtime without the app
    # reports the missing wiring instead of importing the application.
    from hecate_runtime.agent_tool import register_a2a_types

    from hecate.channel.a2a.client.client import A2AClient
    from hecate.channel.a2a.types import Message as A2AMessage

    register_a2a_types(A2AClient, A2AMessage)
    await discover_plugins()
    await replay_agent_plugin_mcp()
    await start_meta_agents(app)
    await register_im_channels(app)
    start_budget_scheduler()
    telemetry_scope = getattr(app.state, "telemetry_scope", None)
    try:
        configure_tracing(app)
        if telemetry_scope is None:
            telemetry_scope = getattr(app.state, "telemetry_scope", None)
        start_monitoring()
        await start_audit_batch_writer()
        await prewarm_sandbox_pool()
        start_tool_decision_pipeline()
        start_security_findings()
        await start_siem_export(app)
        await start_online_evaluation_worker(app)
        await start_durable_worker(app)
        await start_schedule_runtime(app)
        start_recall_indexer()
        from hecate.core.composition.consolidation import start_consolidation

        start_consolidation()

        # Memory lifecycle sweeper (memory-lifecycle-governance) — TTL expiry,
        # capacity eviction, promotion gate. Off by default
        # (MEMORY_LIFECYCLE_ENABLED); an empty policy table resolves every
        # scope to platform defaults, where the L4 layer never expires.
        try:
            from hecate_memory.memory.lifecycle import start_lifecycle_sweeper

            start_lifecycle_sweeper()
        except ImportError:
            pass

        # 4.21 reflection lifecycle — wires the ReflectionEngine + the
        # background confidence evaluator when REFLECTION_ENABLED is on.
        # Off by default (matches the MEMORY_TOOLS_ENABLED / CONSOLIDATION_ENABLED
        # pattern): no scheduler is started, no LLM calls are made, and
        # nothing leaks into the runtime.
        from hecate.core.composition.reflection import start_reflection

        start_reflection()

        try:
            yield
        finally:
            # Shutdown — reverse order.
            try:
                from hecate_memory.memory.lifecycle import stop_lifecycle_sweeper

                await stop_lifecycle_sweeper()
            except ImportError:
                pass
            try:
                from hecate.core.composition.reflection import stop_reflection

                await stop_reflection()
            except ImportError:
                pass
            try:
                from hecate.core.composition.consolidation import stop_consolidation

                await stop_consolidation()
            except ImportError:
                pass
            try:
                from hecate_memory.memory.recall_indexer import stop_recall_indexer

                await stop_recall_indexer()
            except ImportError:
                pass
            await stop_schedule_runtime(app)
            await stop_durable_worker(app)
            online_evaluation_worker = getattr(app.state, "online_evaluation_worker", None)
            if online_evaluation_worker is not None:
                try:
                    await online_evaluation_worker.stop()
                except Exception:
                    logger.exception("Online evaluation worker shutdown failed")
            siem_collector = getattr(app.state, "siem_collector", None)
            if siem_collector is not None:
                try:
                    await siem_collector.stop()
                except Exception:
                    logger.exception("SIEM collector shutdown failed")
    finally:
        from hecate.ops.otel_setup import shutdown_tracing

        if telemetry_scope is not None:
            await shutdown_tracing(app, expected_scope=telemetry_scope)
        meta_scheduler = getattr(app.state, "meta_scheduler", None)
        if meta_scheduler is not None:
            try:
                await meta_scheduler.stop()
            except Exception:
                logger.exception("Meta-agent scheduler shutdown failed")
