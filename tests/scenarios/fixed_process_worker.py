"""Worker process for the fixed-process PostgreSQL matrix (M1-T2 review P1).

A bare fleet worker against one PostgreSQL: it registers the pinned
versioned handler (same module import in every process, so the binding
digest is process-stable) and the synthetic protected tool, then runs the
real claim/lease/dispatch chain. The test's parent process submits the
fixed-process task, kills this process at the approval park, and starts a
sibling process to consume the approved binding — the cross-process wake.

Env contract (set by ``test_fixed_process_pg``):
``DATABASE_URL`` (async), ``HECATE_E2E_DURABLE_DSN`` (sync),
``HECATE_E2E_COUNTER_FILE`` (external-write counter, one JSON line per
write, shared across processes).
"""

from __future__ import annotations

import asyncio
import os
import sys

from tests.scenarios.worker_process_e2e import _TicketExecutor, _wire_synthetic_tool

FIXED_HANDLER_NAME = "pg_fixed_process"
FIXED_HANDLER_DIGEST_DECL = "decl-pg-fixed"


async def pg_fixed_handler(inputs: dict, context) -> dict:
    """One protected external write under a stable business call id."""

    title = str(inputs.get("title") or "fix the ladder")
    result = await context.execute_tool("stub_ticket", {"title": title}, "create-1")
    if os.environ.get("HECATE_E2E_CRASH_AFTER_WRITE") == "1":
        # The external write and its ledger outcome are durable; die before
        # the run's result commits (the review's crash window).
        os._exit(7)
    return {"content": f"ticket:{result.get('content', '')}"}


def _register_handler() -> None:
    from hecate.execution.versioned_handlers import default_handler_registry

    return default_handler_registry.register(FIXED_HANDLER_NAME, 1, pg_fixed_handler, digest=FIXED_HANDLER_DIGEST_DECL)


BINDING = _register_handler()


def _wire_tool_registry() -> None:
    from hecate.core.composition import entry_assembly
    from hecate.tools.tool.registry import ToolRegistry

    def _build(db, skill_ref_manifest=None, *, workspace_id=None):
        registry = ToolRegistry(db=db, builtin_executor=_TicketExecutor(), workspace_id=workspace_id)
        registry._builtin_names = {"stub_ticket", "stub_prepare"}
        return registry

    entry_assembly.build_tool_registry = _build


async def _serve_platform_worker() -> None:
    from fastapi import FastAPI

    from hecate.core.composition.wiring import attach_state_stores, start_durable_worker, stop_durable_worker

    app = FastAPI()
    attach_state_stores(app)
    await start_durable_worker(app)
    try:
        print(f"platform worker ready pid={os.getpid()}", flush=True)
        await asyncio.gather(app.state.durable_worker_task, app.state.durable_relay_task)
    finally:
        await stop_durable_worker(app)


async def _serve() -> None:
    if os.environ.get("HECATE_E2E_PLATFORM_WORKER") == "1":
        await _serve_platform_worker()
        return

    from hecate_durable.storage import SqlDurableStore
    from hecate_durable.worker import DurableWorker, OutboxRelay

    import hecate.execution.task_control as task_control
    from hecate.core.composition.entry_assembly import (
        register_shared_event_store,
        register_shared_registry_session_factory,
    )
    from hecate.core.database import async_session_factory
    from hecate.execution.event_relay import PlatformOutboxProjector
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher
    from hecate.studio.event_state.postgres_store import PostgresEventStore

    # The production composition root registers these during app lifespan;
    # a bare worker registers the same PG-backed stores.
    register_shared_event_store(PostgresEventStore(async_session_factory=async_session_factory))
    register_shared_registry_session_factory(async_session_factory)
    # Fleet workers own every claim; inline dispatch would bypass the
    # process split the test measures.
    task_control._spawn_background = lambda coroutine: coroutine.close()

    store = SqlDurableStore(os.environ["HECATE_E2E_DURABLE_DSN"], source="platform")
    dispatcher = PlatformTaskDispatcher(store, async_session_factory)
    worker = DurableWorker(
        store,
        dispatcher,
        leases=store.leases,
        # This scenario tests replay across an approval park. Leave enough
        # time for cold imports on slower checkouts before that park.
        lease_ttl=float(os.environ.get("HECATE_E2E_LEASE_TTL", "45")),
        poll_interval=0.2,
        max_attempts=3,
    )
    print(f"fixed-process worker ready pid={os.getpid()}", flush=True)
    relay = OutboxRelay(
        store.session_factory, PlatformOutboxProjector(store, async_session_factory), relay_key="platform"
    )
    await asyncio.gather(worker.run_forever(), relay.run_forever())


def main() -> None:
    import logging

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    _wire_synthetic_tool()
    _wire_tool_registry()
    asyncio.run(_serve())


if __name__ == "__main__":
    sys.exit(main())
