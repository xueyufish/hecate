"""Standalone-install smoke test for the ``hecate-runtime`` wheel (M1-T2).

Graph-free kernel smoke — runs against the installed wheel only, from
outside the repository: the controller-path surfaces import and execute
a minimal turn using the shared runtime port, with no ``hecate``
main-application code, repository source path, or optional extras.

Usage (inside a clean venv where the wheel is installed):

    python smoke_run.py          # exit 0 on success, non-zero on failure
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from datetime import UTC, datetime
from importlib.resources import files
from importlib.util import find_spec


def main() -> int:
    try:
        from hecate_runtime.accepted_decision import (
            AcceptedDecisionRecord,
            AcceptedDecisionStore,
            RunRef,
            canonical_decision_digest,
        )
        from hecate_runtime.agent_controller import AgentController, ControllerRunSpec, PortTurnResponderSource
        from hecate_runtime.agent_turn import AgentTurn
        from hecate_runtime.ports import StubRuntimePort
        from hecate_runtime.tool_call_executor import ToolCallExecutor
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: kernel import error: {e}", file=sys.stderr)
        return 1

    if find_spec("hecate") is not None or find_spec("hecate_ops") is not None:
        print("FAIL: standalone runtime environment contains the application or retired Ops package", file=sys.stderr)
        return 2

    # The retired graph stack must be gone from the wheel (M1-T2).
    for retired in (
        "hecate_runtime.pregel",
        "hecate_runtime.compiler",
        "hecate_runtime.channel",
        "hecate_runtime.checkpoint",
        "hecate_runtime.worker",
        "hecate_runtime.workers",
        "hecate_runtime.replay",
        "hecate_runtime.execution_assembly",
        "hecate_runtime.workflow_tool",
    ):
        if find_spec(retired) is not None:
            print(f"FAIL: retired module still packaged: {retired}", file=sys.stderr)
            return 3

    if files("hecate_runtime").joinpath("graph-dsl.schema.json").is_file():
        print("FAIL: retired graph schema still packaged", file=sys.stderr)
        return 3

    class SmokeDecisionStore(AcceptedDecisionStore):
        """Keep the single accepted decision for the smoke run."""

        record: AcceptedDecisionRecord | None = None

        async def lookup(self, run_ref, decision_step_id):
            if self.record is not None and (self.record.run_ref, self.record.decision_step_id) == (
                run_ref,
                decision_step_id,
            ):
                return self.record
            return None

        async def commit(self, record, ownership=None):
            self.record = replace(
                record, accepted_at=datetime.now(UTC).isoformat(), content_digest=canonical_decision_digest(record)
            )
            return self.record

    async def _turn() -> None:
        port = StubRuntimePort()

        async def llm_invoke_structured(messages, config):
            yield {"content": "smoke ok", "tool_calls": None}

        port.llm_invoke_structured = llm_invoke_structured
        messages = [{"role": "user", "content": "Run the smoke turn."}]
        source = PortTurnResponderSource(port, config={"model": "smoke"}, tool_definitions={}, base_refs={})
        store = SmokeDecisionStore()
        turn = AgentTurn(store, source.responder_for(messages, source.frozen_refs()), ToolCallExecutor(port=port))
        result = await AgentController(turn, source).run(
            ControllerRunSpec(run_ref=RunRef("runtime-smoke", "standalone"), base_messages=messages)
        )
        if not result.is_final_answer or result.final_text != "smoke ok" or store.record is None:
            raise RuntimeError(f"controller smoke turn failed: {result}")

    asyncio.run(_turn())
    print("hecate-runtime graph-free smoke OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
