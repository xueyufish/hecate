"""Shared deterministic stubs for the Deep Agents adapter tests.

The scripted host stream replays the exact chunk shape the production
``RuntimePort.llm_invoke_structured`` yields (content deltas, terminal usage,
final assembled tool calls plus ``finish_reason``), so the real Deep Agents
SDK drives multi-turn execution against a deterministic managed path.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any


def tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """One complete OpenAI-format tool call with JSON-encoded arguments."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def scripted_stream(
    *,
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
    finish_reason: str | None = "stop",
) -> list[dict[str, Any]]:
    """The chunk sequence of one managed model call."""
    chunks: list[dict[str, Any]] = []
    if content is not None:
        chunks.append({"content": content, "tool_calls": None})
    if usage is not None:
        chunks.append({"content": None, "tool_calls": None, "usage": dict(usage)})
    chunks.append({"content": None, "tool_calls": tool_calls, "finish_reason": finish_reason})
    return chunks


@dataclass
class ScriptedModel:
    """Host callback replaying scripted model calls and recording every input."""

    turns: list[list[dict[str, Any]]]
    calls: list[dict[str, Any]] = field(default_factory=list)
    fail_on_turn: int | None = None
    fail_message: str = "managed model unavailable"
    gate: asyncio.Event | None = None
    """When set, the matching turn waits on this event before streaming."""
    gate_on_turn: int | None = None

    async def __call__(self, messages: list[dict[str, Any]], config: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        self.calls.append({"messages": [dict(m) for m in messages], "config": dict(config)})
        turn_index = len(self.calls) - 1
        if self.fail_on_turn is not None and turn_index == self.fail_on_turn:
            raise RuntimeError(self.fail_message)
        if self.gate is not None and self.gate_on_turn is not None and turn_index == self.gate_on_turn:
            await self.gate.wait()
        return self._iterate(self.turns[turn_index])

    async def _iterate(self, chunks: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        for chunk in chunks:
            yield chunk

    @property
    def bound_tool_names(self) -> list[list[str]]:
        """Tool names bound per call, in call order."""
        return [[tool["function"]["name"] for tool in call["config"].get("tools") or []] for call in self.calls]

    @property
    def seen_user_texts(self) -> list[str]:
        """User-role message texts of the latest call."""
        if not self.calls:
            return []
        return [str(m.get("content")) for m in self.calls[-1]["messages"] if m.get("role") == "user"]


@dataclass
class RecordingExecutor:
    """Controlled tool executor recording every authorized dispatch."""

    results: dict[str, Any] = field(default_factory=dict)
    dispatches: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    error_on: str | None = None

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.dispatches.append((name, dict(arguments)))
        if self.error_on == name:
            raise RuntimeError(f"tool {name} exploded")
        return self.results.get(name, {"ok": True, "name": name})


# --- M2-T1b doubles -----------------------------------------------------------------


class MemoryHarnessCheckpointStore:
    """In-memory ``HarnessCheckpointStore`` double with fault injection."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.fail_reads = False
        self.corrupt_next_load: str | None = None
        self.saves: list[Any] = []
        self.current_fence: Any = None
        """When set, writes must present this exact live fence generation."""

    async def load(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str):
        row = self._rows.get((thread_id, checkpoint_ns, checkpoint_id))
        if row is None:
            return None
        return self._decode(row, checkpoint_id)

    async def load_latest(self, thread_id: str, checkpoint_ns: str):
        candidates = [k for k in self._rows if k[0] == thread_id and k[1] == checkpoint_ns]
        if not candidates:
            return None
        best = max(candidates, key=lambda k: (self._rows[k]["write_epoch"], k[2]))
        return self._decode(self._rows[best], best[2])

    async def save(self, record, *, expected_lease=None):
        self.saves.append(record)
        fence_conflict = (
            self.current_fence is not None
            and expected_lease is not None
            and (
                expected_lease.fencing_token != self.current_fence.fencing_token
                or expected_lease.holder != self.current_fence.holder
            )
        )
        if fence_conflict:
            from hecate_runtime.harness_checkpoint import StaleHarnessCheckpointWriteError

            raise StaleHarnessCheckpointWriteError(
                record.thread_id, record.write_epoch, self.current_fence.fencing_token
            )
        key = (record.thread_id, record.checkpoint_ns, record.checkpoint_id)
        existing = self._rows.get(key)
        current_max = 0
        for (tid, ns, _cid), row in self._rows.items():
            if tid == record.thread_id and ns == record.checkpoint_ns:
                current_max = max(current_max, row["write_epoch"])
        from hecate_runtime.harness_checkpoint import StaleHarnessCheckpointWriteError

        if existing is not None:
            if record.write_epoch == existing["write_epoch"]:
                self._rows[key] = {"record": record, "write_epoch": record.write_epoch}
                return
            if record.write_epoch < existing["write_epoch"]:
                raise StaleHarnessCheckpointWriteError(record.thread_id, record.write_epoch, existing["write_epoch"])
            # fenced overwrite: same row progresses to a newer epoch
            self._rows[key] = {"record": record, "write_epoch": record.write_epoch}
            return
        if record.write_epoch <= current_max:
            raise StaleHarnessCheckpointWriteError(record.thread_id, record.write_epoch, current_max)
        self._rows[key] = {
            "record": record,
            "write_epoch": record.write_epoch,
        }

    async def list(self, thread_id: str, checkpoint_ns: str, *, limit: int = 10):
        rows = [
            self._decode(self._rows[k], k[2])
            for k in sorted(self._rows, key=lambda k: self._rows[k]["write_epoch"], reverse=True)
            if k[0] == thread_id and k[1] == checkpoint_ns
        ]
        return rows[:limit]

    async def delete_thread(self, thread_id: str) -> int:
        keys = [k for k in self._rows if k[0] == thread_id]
        for key in keys:
            del self._rows[key]
        return len(keys)

    async def current_epoch(self, thread_id: str, checkpoint_ns: str) -> int:
        epochs = [
            r["write_epoch"] for (tid, ns, _c), r in self._rows.items() if tid == thread_id and ns == checkpoint_ns
        ]
        return max(epochs, default=0)

    def _decode(self, row: dict[str, Any], checkpoint_id: str):
        from hecate_runtime.harness_checkpoint import (
            HarnessCheckpointRecord,
            HarnessCheckpointUnavailableError,
        )

        if self.fail_reads:
            raise HarnessCheckpointUnavailableError("store down")
        record: HarnessCheckpointRecord = row["record"]
        if self.corrupt_next_load == checkpoint_id:
            return HarnessCheckpointRecord(
                thread_id=record.thread_id,
                checkpoint_ns=record.checkpoint_ns,
                checkpoint_id=record.checkpoint_id,
                parent_checkpoint_id=record.parent_checkpoint_id,
                write_epoch=record.write_epoch,
                binding_digest=record.binding_digest,
                body={"checkpoint_payload": "not-a-real-payload", "checkpoint_type": "json"},
                metadata=record.metadata,
            )
        return record

    def checkpoint_id_values(self) -> Sequence[str]:
        # `list` is shadowed by the store method in this class scope, hence
        # the explicit alias-free name.
        return [key[2] for key in self._rows]


class StubGovernedGateway:
    """In-memory governed gateway double: ledger-like receipts, policy, waits.

    Executes each committed action at most once; completed actions replay
    their receipts (cross-restart recovery semantics) without re-executing.
    """

    def __init__(
        self,
        *,
        executor: RecordingExecutor | None = None,
        policy: Any = None,
        approval: Any = None,
        require_approval_on: set[str] | None = None,
        inherit: StubGovernedGateway | None = None,
    ) -> None:
        self.executor = executor or RecordingExecutor()
        self.policy = policy
        self.approval = approval
        self.require_approval_on = require_approval_on or set()
        self.stop_on: set[str] = set()
        self.lease_lost_on: set[str] = set()
        self._decisions: dict[str, list[dict[str, Any]]] = {}
        self._call_to_action: dict[str, tuple[str, dict[str, Any]]] = {}
        self._receipts: dict[str, str] = {}
        self.registered: list[str] = []
        self._approval_asked: set[str] = set()
        self.trace: list[tuple[str, str]] = []
        self.receipt_payload: Any = None
        """When set, the replayed receipt content is this object's JSON."""
        if inherit is not None:
            # A fresh "process" reads the same durable facts: committed
            # decisions and receipts survive; the trace does not.
            self._decisions = inherit._decisions
            self._call_to_action = inherit._call_to_action
            self._receipts = inherit._receipts
            self._approval_asked = set(inherit._approval_asked)

    async def register_batch(self, proposals: list[Any]) -> str:
        step_id = "turn-" + "-".join(p.call_id for p in proposals)
        self.registered.append(step_id)
        for proposal in proposals:
            self._call_to_action[proposal.call_id] = (step_id, dict(arguments=proposal.arguments, name=proposal.name))
        self._decisions[step_id] = [{"call_id": p.call_id, "name": p.name, "arguments": p.arguments} for p in proposals]
        self.trace.append(("register", step_id))
        return step_id

    async def recover_pending_batch(self) -> dict[str, Any]:
        from hecate_deepagents.tools import ActionExecutionRef

        pending: dict[str, ActionExecutionRef] = {}
        for step_id, calls in self._decisions.items():
            for call in calls:
                call_id = call["call_id"]
                if call_id in self._receipts:
                    continue
                entry = self._call_to_action.get(call_id)
                if entry is None:
                    continue
                pending[call_id] = ActionExecutionRef(
                    decision_step_id=step_id, action_key=call_id, execution_id=f"exec-{call_id}"
                )
        return pending

    async def resolve(self, call_id: str):
        from hecate_deepagents.tools import ActionExecutionRef

        entry = self._call_to_action.get(call_id)
        if entry is None:
            return None
        step_id, _call = entry
        return ActionExecutionRef(decision_step_id=step_id, action_key=call_id, execution_id=f"exec-{call_id}")

    async def execute(self, ref):
        from hecate_deepagents.tools import ControlledActionResult

        # This stub keys actions by the framework call id (the stable identity
        # derivation is the durable gateway's job, exercised in its own tests).
        entry = self._call_to_action.get(ref.action_key)
        if entry is None:
            return ControlledActionResult(status="withheld", content="unknown action")
        step_id, call = entry
        call_id = ref.action_key
        if call_id in self.stop_on:
            return ControlledActionResult(
                status="stopped",
                content="previous execution outcome is unknown",
                ref=ref,
                stop_reason="outcome_unknown",
            )
        if call_id in self.lease_lost_on:
            return ControlledActionResult(
                status="stopped", content="execution lease expired", ref=ref, stop_reason="lease_expired"
            )
        if call_id in self._receipts:
            return ControlledActionResult(status="succeeded", content=self._receipts[call_id], ref=ref)
        if call["name"] in self.require_approval_on and call_id not in self._approval_asked:
            self._approval_asked.add(call_id)
            verdict = "pending" if self.approval is None else await self.approval(call)
            if verdict == "pending":
                return ControlledActionResult(
                    status="paused",
                    content="waiting for approval",
                    ref=ref,
                    wait={"wait_kind": "approval", "decision_step_id": step_id, "call_id": call_id},
                )
            if verdict == "denied":
                return ControlledActionResult(status="withheld", content="tool denied by approval", ref=ref)
        verdict = "allow" if self.policy is None else await self.policy(call["name"], call["arguments"])
        if verdict != "allow":
            return ControlledActionResult(status="withheld", content="tool denied by policy", ref=ref)
        self.trace.append(("dispatch", call_id))
        await self.executor(call["name"], call["arguments"])
        payload = self.receipt_payload if self.receipt_payload is not None else {"ok": True, "name": call["name"]}
        self._receipts[call_id] = json.dumps(payload, ensure_ascii=False)
        return ControlledActionResult(status="succeeded", content=self._receipts[call_id], ref=ref)
