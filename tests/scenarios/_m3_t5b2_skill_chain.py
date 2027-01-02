"""Child-side execution of the real frozen-Skill chain (JD25–JD28).

The process runs the production ``PlatformTaskDispatcher``: the task's frozen
AgentVersion pins Skill version A, the model proposes ``load_skill`` and then
the controlled Gateway write, the one-time approval is consumed at the real
dispatch, the REST executor sends the business request, and the reference
downstream commits it and drops the connection. The process then exits at the
HTTP boundary without any trusted receipt. Only test-owned observation hooks
are installed here; every production seam (Skill catalog freeze, model budget,
approval ledger, action ledger, Gateway executor) stays the real one.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from hecate_durable.storage.lease import LeaseManager, task_dispatch_lease_key
from hecate_durable.storage.models import ActionIntentRow, LeaseRow
from hecate_durable.worker import DurableWorker
from sqlalchemy import select

from hecate.core.composition.governance import GovernanceService, PlatformGovernance
from hecate.execution.task_control import task_ref_of
from hecate.execution.task_dispatcher import PlatformTaskDispatcher
from hecate.models.skill import ControllerSkillCatalogModel
from hecate.models.skill_version import SkillVersionModel
from tests.scenarios._m3_t5b2_process import CRASH_EXIT, AuditedApprovalLedger
from tests.test_execution._agent_child_db import open_store_and_sessions

CONFIG_ENV = "HECATE_M3_T5B2_SKILL"


class _Delta:
    """One streamed tool-call delta in the shape the adapter accumulates."""

    def __init__(self, index: int, call_id: str, name: str, arguments: str) -> None:
        self.index = index
        self.id = call_id
        self.type = "function"
        self.function = SimpleNamespace(name=name, arguments=arguments)


def _log(config: dict, **data) -> None:
    """Append one observation; ``os._exit`` follows the crash, so every line is flushed."""
    data.setdefault("pid", os.getpid())
    with Path(config["events"]).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(data, default=str, allow_nan=False) + "\n")


class ChainProvider:
    """Deterministic provider: load the pinned Skill, then propose the controlled write."""

    name = "frozen-skill-chain"

    def __init__(self, config: dict) -> None:
        self._config = config
        self.turns = 0

    async def chat_stream(self, *, messages, model=None, tools=None, **kwargs):
        results = [message for message in messages if message.get("role") == "tool"]
        names = {tool["function"]["name"] for tool in tools or []}
        self.turns += 1
        _log(self._config, kind="model_turn", turn=self.turns, tools=sorted(names))
        if not results:
            name, arguments = "load_skill", {"skill_name": self._config["skill_name"]}
        elif len(results) == 1 and "load_skill" in names:
            text = str(results[-1].get("content"))
            _log(
                self._config,
                kind="skill_loaded",
                frozen_instructions=self._config["instructions_a"] in text,
                later_instructions=self._config["instructions_b"] in text,
                load_calls=len(results),
            )
            name, arguments = self._config["tool"], self._config["arguments"]
        else:
            yield {"content": json.dumps({"answer": "chain complete"}), "tool_calls": None, "finish_reason": "stop"}
            yield {
                "content": None,
                "tool_calls": None,
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }
            return
        yield {
            "content": "",
            "tool_calls": [_Delta(0, f"chain-call-{self.turns}", name, json.dumps(arguments))],
        }
        yield {
            "content": None,
            "tool_calls": None,
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    async def chat(self, *, messages, model=None, tools=None, **kwargs):
        chunks = [chunk async for chunk in self.chat_stream(messages=messages, model=model, tools=tools, **kwargs)]
        calls = next((chunk["tool_calls"] for chunk in chunks if chunk.get("tool_calls")), None)
        return SimpleNamespace(
            content=json.dumps({"answer": "chain complete"}) if not calls else "",
            model=model or self.name,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        )


def _install_observations(config: dict, store) -> None:
    """Observe the production seams without replacing them: budget keys, approval checks, the send."""
    import hecate_llm.service as llm_module

    import hecate.enterprise.governance_ledgers as ledgers
    from hecate.core.config import settings

    settings.QUOTA_ENABLED = True
    settings.DEEPAGENTS_HARNESS_ENABLED = False
    llm_module.llm_service = ChainProvider(config)
    # The production composition resolves the ledger class at call time; the audited subclass
    # records every committed one-time consumption in the same transaction as its CAS.
    ledgers.SqlApprovalLedger = AuditedApprovalLedger

    begin = PlatformGovernance.begin_model_call

    async def begin_model_call(self, *, estimated_units: int = 1):
        key = await begin(self, estimated_units=estimated_units)
        _log(config, kind="model_reservation", key=key, estimated_units=estimated_units)
        return key

    PlatformGovernance.begin_model_call = begin_model_call

    check = GovernanceService.check_approval

    async def check_approval(self, *args, **kwargs):
        _log(config, kind="approval_check")
        return await check(self, *args, **kwargs)

    GovernanceService.check_approval = check_approval

    send = httpx.AsyncClient.send

    async def send_and_exit(self, request, *args, **kwargs):
        target = str(request.url)
        if not target.startswith(config["url"]) or request.method != "POST":
            return await send(self, request, *args, **kwargs)
        _log(config, kind="dispatch", url=target)
        try:
            return await send(self, request, *args, **kwargs)
        except httpx.RequestError:
            # The downstream committed the request and dropped the connection: the trusted receipt
            # is lost. Record the durable ownership, then leave without any outcome.
            with store.session_factory() as session:
                lease = session.get(
                    LeaseRow, task_dispatch_lease_key(task_ref_of(config["task"]).issuer_domain, config["task"])
                )
                intent = session.get(ActionIntentRow, config["invocation"])
                facts = {
                    "kind": "receipt_lost",
                    "lease": {
                        "lease_key": lease.lease_key,
                        "holder": lease.holder,
                        "fencing_token": lease.fencing_token,
                        "expires_at": lease.expires_at,
                    }
                    if lease is not None
                    else None,
                    "claim_token": intent.claim_token if intent is not None else None,
                    "intent_active": intent.active if intent is not None else None,
                    "invocation": config["invocation"],
                }
            _log(config, **facts)
            os._exit(CRASH_EXIT)

    httpx.AsyncClient.send = send_and_exit


async def _catalog_facts(config: dict, sessions, task_id: str) -> dict:
    """Read the frozen catalog the production dispatcher bound to this task."""
    from uuid import UUID

    async with sessions() as db:
        catalog = await db.scalar(
            select(ControllerSkillCatalogModel).where(ControllerSkillCatalogModel.task_id == UUID(task_id))
        )
        later = await db.scalar(
            select(SkillVersionModel).where(
                SkillVersionModel.skill_id == UUID(config["skill_id"]), SkillVersionModel.version == 2
            )
        )
        if catalog is None:
            return {"pinned": False}
        pin = catalog.pins.get(config["skill_name"]) or {}
        return {
            "pinned": True,
            "pin_skill_id": pin.get("skill_id"),
            "pin_version": pin.get("version"),
            "pin_version_sha256": pin.get("version_sha256"),
            "later_version_published": later is not None,
        }


async def main() -> None:
    """Drive the designated task through the production dispatcher and report what was observed."""
    mode, task_id = sys.argv[1:]
    task_ref = task_ref_of(task_id)
    config = json.loads(os.environ[CONFIG_ENV])
    config.setdefault("task", task_id)
    store, engine, sessions = open_store_and_sessions()
    lease_clock = datetime.fromisoformat(config["lease_clock"]).astimezone(UTC)
    store.leases = LeaseManager(store.session_factory, clock=lambda: lease_clock)
    import hecate.core.database as database

    database.async_session_factory = sessions
    _install_observations(config, store)
    try:
        if mode != "write":
            raise ValueError("unknown chain mode")
        worker = DurableWorker(store, PlatformTaskDispatcher(store, sessions), leases=store.leases)
        await worker.dispatch_once(task_ref)
        state = await asyncio.to_thread(store.get_task_state, task_ref)
        assert state is not None
        wait = (state.extra or {}).get("wait") or {}
        catalog = await _catalog_facts(config, sessions, task_id)
        print(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "state": state.lifecycle_state.value,
                    "reason": state.extra.get("last_error"),
                    "wait": wait,
                    "catalog": catalog,
                },
                default=str,
            ),
            flush=True,
        )
    finally:
        await engine.dispose()
        store.dispose()


if __name__ == "__main__":
    asyncio.run(main())
