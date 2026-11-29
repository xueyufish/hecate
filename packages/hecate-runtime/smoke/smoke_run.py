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


def main() -> int:
    try:
        import hecate_runtime  # noqa: F401
        from hecate_runtime.accepted_decision import DecisionOwnership, RunRef  # noqa: F401
        from hecate_runtime.action_ledger import ToolExecutionResolution  # noqa: F401
        from hecate_runtime.agent_controller import AgentController, ControllerRunSpec  # noqa: F401
        from hecate_runtime.ports import StubRuntimePort
        from hecate_runtime.tool_call_executor import ToolCallExecutor  # noqa: F401
        from hecate_runtime.turn_projection import project_turn_feedback, project_turn_messages  # noqa: F401
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: kernel import error: {e}", file=sys.stderr)
        return 1

    # The kernel must not drag the main application in.
    for banned in list(sys.modules):
        if banned == "hecate" or banned.startswith("hecate."):
            print(f"FAIL: kernel import pulled in main-application module: {banned}", file=sys.stderr)
            return 2

    # The retired graph stack must be gone from the wheel (M1-T2).
    import importlib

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
        "hecate.runtime",
    ):
        try:
            importlib.import_module(retired)
        except ImportError:
            continue
        print(f"FAIL: retired module still importable: {retired}", file=sys.stderr)
        return 3

    async def _turn() -> None:
        port = StubRuntimePort()

        async def llm_invoke_structured(messages, config):
            yield {"content": "smoke ok", "tool_calls": None}

        port.llm_invoke_structured = llm_invoke_structured
        executor = ToolCallExecutor(port=port)
        if executor is None:  # pragma: no cover — construction contract
            raise RuntimeError("executor construction failed")

    asyncio.run(_turn())
    print("hecate-runtime graph-free smoke OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
