"""Durable governed recovery on the real stack (M2-T1b §6.4/§6.6).

Explicit platform assembly end to end: the real Deep Agents SDK drives the
graph, decisions/claims/leases/checkpoints live in one durable SQLite file,
and the business write posts to an independent loopback HTTP service whose
request log is the downstream truth (实验三's observation requirement: the
ledger alone never proves once-only dispatch).

Cross-process means it: the resume path runs in fresh store/gateway/adapter
instances over the same file — only durable facts cross the boundary.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import uuid
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from hecate_deepagents import DeepAgentsAdapter, ToolBridge, ToolDefinition
from hecate_durable.contracts.durable import IdempotencyKey
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore, SqlActionLedgerHook
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.harness_checkpoints import attach_harness_checkpoint_store, attach_harness_run_record_store
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import Base
from hecate_runtime.accepted_decision import RunRef, StaleDecisionFenceError
from hecate_runtime.ports import StubRuntimePort
from hecate_runtime.tool_call_executor import ToolCallExecutor

from hecate.execution.deepagents_governed import DurableGovernedActionGateway, PolicyCallback

pytestmark = pytest.mark.timeout(300)

ISSUER = "hecate"
RUN_ID = "dar-9f1"


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _scripted_model(turns: list[list[dict[str, Any]]]) -> Any:
    """Deterministic host model callback replaying the given chunk turns."""
    calls: list[list[dict[str, Any]]] = []

    async def stream(messages: list[dict[str, Any]], config: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        calls.append([dict(m) for m in messages])
        for chunk in turns[len(calls) - 1]:
            yield chunk

    stream.calls = calls  # type: ignore[attr-defined]
    return stream


def _proposal_chunks(call_id: str = "c1") -> list[dict[str, Any]]:
    return [
        {
            "content": None,
            "tool_calls": [_tool_call(call_id, "ship_order", {"order_id": "A-1"})],
            "finish_reason": "tool_calls",
        }
    ]


def _final_chunks() -> list[dict[str, Any]]:
    return [
        {"content": "订单已发货。", "tool_calls": None},
        {"content": None, "tool_calls": None, "finish_reason": "stop"},
    ]


class WriteService(ThreadingHTTPServer):
    """The independent downstream write target with fault injection."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _WriteHandler)
        self.requests: list[dict[str, Any]] = []
        self.drop_responses = False

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


class _WriteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - HTTP callback
        return

    def do_POST(self) -> None:  # noqa: N802 - HTTP callback
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        service: WriteService = self.server  # type: ignore[assignment]
        # The write takes effect on the downstream FIRST; the fault window is
        # "written but the response never arrived".
        service.requests.append({"path": self.path, "body": body})
        if service.drop_responses:
            self.connection.close()
            return
        payload = json.dumps({"status": "ok", "shipment_id": "SHP-1"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _BusinessPort(StubRuntimePort):
    """The host business dispatch: posts to the real downstream service."""

    def __init__(self, service_url: str) -> None:
        self.service_url = service_url
        self.dispatches: list[tuple[str, dict[str, Any]]] = []

    async def tool_execute(self, name, args, context=None):  # noqa: ANN001
        self.dispatches.append((name, dict(args)))
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            response = await client.post(f"{self.service_url}/v2/shipments", json=dict(args))
        response.raise_for_status()
        return dict(response.json())


def _bridge(port: _BusinessPort) -> ToolBridge:
    return ToolBridge(
        [
            ToolDefinition(
                name="ship_order",
                description="Ship an order (business write)",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            )
        ],
        port.tool_execute,  # only used off the governed path
    )


class _Harness:
    """One worker "process": durable store + lease + executor + gateway."""

    def __init__(
        self,
        url: str,
        *,
        holder: str,
        service_url: str,
        task_id: str,
        run_id: str,
        approval: str | None = None,
        policy: PolicyCallback | None = None,
        install_approval_gate: bool = True,
        persist_wait: bool = True,
        workspace_id: str | None = "ws-1",
        adopt_original_run: RunRef | None = None,
    ) -> None:
        self.store = SqlDurableStore(url)
        Base.metadata.create_all(self.store.engine)
        self.task_ref = BackendRef(RefKind.TASK, ISSUER, task_id)
        self.run_backend_ref = BackendRef(RefKind.RUN, ISSUER, run_id)
        self.run_ref = RunRef(issuer_domain=ISSUER, run_id=run_id)
        self.holder = holder
        self.lease = self.store.leases.acquire(task_dispatch_lease_key(ISSUER, task_id), holder=holder, ttl_seconds=900)
        assert self.lease is not None, "worker must hold the task dispatch lease"
        self.waits: list[dict[str, Any]] = []
        self.approval = approval
        hook = SqlActionLedgerHook(
            self.store, task_ref=self.task_ref, run_ref=self.run_backend_ref, holder=holder, lease=self.lease
        )
        self.port = _BusinessPort(service_url)
        self.executor = ToolCallExecutor(port=self.port, action_hook=hook)
        self.gateway = DurableGovernedActionGateway(
            store=self.store,
            task_ref=self.task_ref,
            run_ref=self.run_ref,
            holder=holder,
            lease=self.lease,
            executor=self.executor,
            policy=policy,
            approval_gate=self._gate if install_approval_gate else None,
            record_wait=self._record_wait if persist_wait else None,
            tool_side_effects={"ship_order": "non_idempotent_write"},
            tool_schemas={
                "ship_order": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                }
            },
            business_port=self.port,
            workspace_id=workspace_id,
            adopt_original_run=adopt_original_run,
        )
        self.checkpoint_store = attach_harness_checkpoint_store(self.store)

    def submit_task(self) -> None:
        self.store.submit_task(
            key=IdempotencyKey(
                key=f"idem-{self.run_ref.run_id}",
                subject="subject-1",
                workspace="ws-1",
                request_digest="d" * 32,
            ),
            task_ref=self.task_ref,
            run_ref=self.run_backend_ref,
            input_payload={"messages": [{"role": "user", "content": "发货 A-1"}]},
        )

    async def _record_wait(self, wait: dict[str, Any]) -> None:
        self.waits.append(wait)

    async def _gate(self, action_view: dict[str, Any]) -> str:
        return "pending" if self.approval is None else self.approval

    def adapter_with_model(self, model: Any) -> DeepAgentsAdapter:
        return DeepAgentsAdapter(
            managed_stream=model,
            tool_bridge=_bridge(self.port),
            system_prompt="回答订单问题。",
            checkpoint_store=self.checkpoint_store,
            gateway=self.gateway,
        )

    def dispose(self) -> None:
        # Simulate the worker going away: the dispatch lease is given up so
        # the successor's takeover bumps the fencing token (B28 semantics).
        with contextlib.suppress(Exception):
            self.store.leases.release(task_dispatch_lease_key(ISSUER, self.task_ref.id), self.holder)
        self.store.dispose()


def original_execution_id(worker: _Harness) -> str:
    """The stable execution id of the run's first committed action."""
    decisions = SqlAcceptedDecisionStore(worker.store).list_run_sync(worker.run_ref)
    action = decisions[0].actions[0]
    from hecate_runtime.accepted_action_step import execution_id_for_action

    return execution_id_for_action(worker.run_ref, decisions[0].decision_step_id, action.action_key)


@pytest.fixture()
def service() -> Any:
    server = WriteService()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.fixture()
def durable_url(tmp_path: Any) -> str:
    return f"sqlite:///{(tmp_path / 'governed.db').as_posix()}"


async def test_harness_correction_trigger_recovers_between_workers(service: WriteService, durable_url: str) -> None:
    """A persisted trigger precedes feedback, and a fresh lease consumes it exactly once."""
    from hecate_durable.contracts.durable import TaskLifecycleState
    from hecate_durable.harness_continuation import DurableHarnessContinuation
    from hecate_runtime.agent_controller import ControllerContinuationPolicy
    from hecate_runtime.delivery_acceptance import declared_acceptance

    task_id = f"correction-{uuid.uuid4().hex[:12]}"
    first = _Harness(durable_url, holder="first", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    first.submit_task()
    first.store.apply_task_state(first.task_ref, TaskLifecycleState.RUNNING)
    declaration = declared_acceptance({"required_checks": [{"kind": "content_contains", "value": "verified"}]})
    assert declaration is not None
    policy = ControllerContinuationPolicy(max_continuations=1)

    def continuation(worker: _Harness) -> DurableHarnessContinuation:
        return DurableHarnessContinuation(
            store=worker.store,
            task_ref=worker.task_ref,
            run_ref=worker.run_ref,
            lease=worker.lease,
            policy=policy,
            acceptance=declaration,
            evaluator={"host": "test"},
            max_model_calls=4,
        )

    try:
        adapter = first.adapter_with_model(_scripted_model([[{"content": "incomplete", "tool_calls": None}]]))
        result = await adapter.run([{"role": "user", "content": "verify"}], run_id=RUN_ID)
        _, _, trigger = await continuation(first).candidate(result.final_text or "")
        assert trigger is not None
    finally:
        first.dispose()

    second = _Harness(durable_url, holder="second", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    try:
        model = _scripted_model([[{"content": "verified", "tool_calls": None}]])
        adapter = second.adapter_with_model(model)
        correction = continuation(second)
        pending = await correction.pending_feedback(adapter, RUN_ID)
        assert pending is not None
        revision, messages = pending
        result = await adapter.start(messages, run_id=RUN_ID, resume=True, input_revision_id=revision).wait()
        assert result.status == "succeeded"
        _, accepted, trigger = await correction.candidate(result.final_text or "")
        assert accepted["status"] == "passed"
        assert trigger is None
        assert await correction.pending_feedback(adapter, RUN_ID) is None
        assert len(second.store.get_task_state(second.task_ref).extra["continuation"]["attempts"]) == 1
        assert not service.requests
    finally:
        second.dispose()


async def test_harness_unavailable_acceptance_never_creates_trigger(service: WriteService, durable_url: str) -> None:
    """A persisted required check unavailable to this checker cannot authorize correction."""
    from hecate_durable.contracts.durable import TaskLifecycleState
    from hecate_durable.harness_continuation import DurableHarnessContinuation
    from hecate_runtime.agent_controller import ControllerContinuationPolicy
    from hecate_runtime.delivery_acceptance import declared_acceptance

    worker = _Harness(durable_url, holder="worker", service_url=service.url, task_id="unavailable-check", run_id=RUN_ID)
    worker.submit_task()
    worker.store.apply_task_state(worker.task_ref, TaskLifecycleState.RUNNING)
    acceptance = declared_acceptance({"version": 1, "required_checks": [{"kind": "future_check"}]})
    assert acceptance is not None
    correction = DurableHarnessContinuation(
        store=worker.store,
        task_ref=worker.task_ref,
        run_ref=worker.run_ref,
        lease=worker.lease,
        policy=ControllerContinuationPolicy(max_continuations=2),
        acceptance=acceptance,
        evaluator={"host": "test"},
        max_model_calls=4,
    )
    try:
        model = _scripted_model([[{"content": "candidate", "tool_calls": None}]])
        adapter = worker.adapter_with_model(model)
        result = await adapter.run([{"role": "user", "content": "verify"}], run_id=RUN_ID)
        decision, receipt, trigger = await correction.candidate(result.final_text or "")
        assert receipt["status"] == "acceptance_unverified"
        assert receipt["checks"][0]["status"] == "unverified"
        assert trigger is None
        assert await correction.pending_feedback(adapter, RUN_ID) is None
        assert not (worker.store.get_task_state(worker.task_ref).extra or {}).get("continuation")
        assert SqlAcceptedDecisionStore(worker.store).list_run_sync(worker.run_ref) == [decision]
        assert len(model.calls) == 1
        assert not service.requests
    finally:
        worker.dispose()


@pytest.mark.parametrize("drift", ["policy", "candidate"])
async def test_harness_continuation_refuses_drifted_record(service: WriteService, durable_url: str, drift: str) -> None:
    """Persisted policy or candidate drift is rejected before any feedback is restored."""
    from copy import deepcopy

    from hecate_durable.contracts.durable import TaskLifecycleState
    from hecate_durable.harness_continuation import DurableHarnessContinuation
    from hecate_runtime.agent_controller import ControllerContinuationPolicy
    from hecate_runtime.delivery_acceptance import declared_acceptance

    worker = _Harness(durable_url, holder="worker", service_url=service.url, task_id="drifted-trigger", run_id=RUN_ID)
    worker.submit_task()
    worker.store.apply_task_state(worker.task_ref, TaskLifecycleState.RUNNING)
    acceptance = declared_acceptance({"required_checks": [{"kind": "content_contains", "value": "verified"}]})
    assert acceptance is not None
    correction = DurableHarnessContinuation(
        store=worker.store,
        task_ref=worker.task_ref,
        run_ref=worker.run_ref,
        lease=worker.lease,
        policy=ControllerContinuationPolicy(max_continuations=2),
        acceptance=acceptance,
        evaluator={"host": "test"},
        max_model_calls=4,
    )
    try:
        model = _scripted_model([[{"content": "incomplete", "tool_calls": None}]])
        adapter = worker.adapter_with_model(model)
        result = await adapter.run([{"role": "user", "content": "verify"}], run_id=RUN_ID)
        decision, _, trigger = await correction.candidate(result.final_text or "")
        assert trigger is not None
        block = deepcopy(worker.store.get_task_state(worker.task_ref).extra["continuation"])
        if drift == "policy":
            block["policy_sha256"] = "0" * 64
        else:
            block["attempts"][0]["candidate_digest"] = "0" * 64
        worker.store.update_task_extra(worker.task_ref, {"continuation": block}, lease=worker.lease)
        with pytest.raises(ValueError, match="policy|receipt binding"):
            await correction.pending_feedback(adapter, RUN_ID)
        with pytest.raises(ValueError, match="policy|receipt binding"):
            await correction.candidate("another candidate")
        assert len(worker.store.get_task_state(worker.task_ref).extra["continuation"]["attempts"]) == 1
        assert SqlAcceptedDecisionStore(worker.store).list_run_sync(worker.run_ref) == [decision]
        assert len(model.calls) == 1
        assert not service.requests
    finally:
        worker.dispose()


async def test_backend_recovers_withheld_batch_then_persisted_correction(
    service: WriteService, durable_url: str, monkeypatch
) -> None:
    """A denied accepted action has no claim, yet its completed checkpoint may be corrected once after takeover."""
    from hecate_durable.contracts.durable import TaskLifecycleState
    from hecate_durable.harness_continuation import DurableHarnessContinuation
    from hecate_durable.harness_metrics import DurableHarnessMetrics
    from hecate_runtime.agent_controller import ControllerContinuationPolicy
    from hecate_runtime.delivery_acceptance import declared_acceptance

    from hecate.contracts.execution.request import ExecutionRequest
    from hecate.core.composition.deepagents import assemble_deepagents_config, create_deepagents_backend
    from hecate.execution.backend import RunState
    from tests.test_execution.conftest import SAMPLES_DIR, load_sample

    task_id = f"withheld-correction-{uuid.uuid4().hex[:12]}"
    acceptance = declared_acceptance({"required_checks": [{"kind": "content_contains", "value": "verified"}]})
    assert acceptance is not None
    policy = ControllerContinuationPolicy(max_continuations=2)

    async def ask(*args):
        return "ask"

    def setup(worker, script):
        metrics = DurableHarnessMetrics(worker.store, worker.task_ref)

        async def model(messages, config):
            metrics.begin(messages, worker.lease)
            async for chunk in script(messages, config):
                yield chunk
            usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
            metrics.record_usage(usage, worker.lease)
            yield {"usage": usage, "content": None, "tool_calls": None}

        class Port:
            llm_invoke_structured = staticmethod(model)

        config = assemble_deepagents_config(
            Port(),
            model_config={"model": "authorized/model"},
            system_prompt="verify shipment",
            tool_bridge=_bridge(worker.port),
            checkpoint_store=worker.checkpoint_store,
            gateway=worker.gateway,
            lease=worker.lease,
        )
        config["synchronous_checkpoints"] = True
        config["metrics"] = metrics
        config["continuation"] = DurableHarnessContinuation(
            store=worker.store,
            task_ref=worker.task_ref,
            run_ref=worker.run_ref,
            lease=worker.lease,
            policy=policy,
            acceptance=acceptance,
            evaluator={"host": "test"},
            max_model_calls=8,
        )
        backend = create_deepagents_backend(
            durable_mode=True, run_record_store=attach_harness_run_record_store(worker.store), workspace_id="ws-1"
        )
        data = load_sample(SAMPLES_DIR / "requests" / "submit-minimal.json")
        data.update(
            idempotency_key=f"idem-{task_id}",
            task_ref=worker.task_ref.to_dict(),
            input={"messages": [{"role": "user", "content": "verify"}]},
            backend_config_ns={"deepagents": config},
        )
        return backend, ExecutionRequest.from_dict(data)

    first = _Harness(
        durable_url,
        holder="first",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="denied",
        policy=ask,
    )
    first.submit_task()
    first.store.apply_task_state(first.task_ref, TaskLifecycleState.RUNNING)
    crashed = asyncio.Event()
    start = DeepAgentsAdapter.start

    def crash_before_feedback(self, *args, **kwargs):
        if (kwargs.get("input_revision_id") or "").startswith("continuation-") and not crashed.is_set():
            crashed.set()
            raise asyncio.CancelledError()
        return start(self, *args, **kwargs)

    monkeypatch.setattr(DeepAgentsAdapter, "start", crash_before_feedback)
    try:
        backend, request = setup(
            first, _scripted_model([_proposal_chunks(), [{"content": "incomplete", "tool_calls": None}]])
        )
        receipt = backend.submit(request)
        await asyncio.wait_for(crashed.wait(), timeout=20)
        record = first.store.get_task_state(first.task_ref)
        assert len(record.extra["continuation"]["attempts"]) == 1
        assert next(iter(record.extra["harness_pending_actions"].values()))["status"] == "withheld"
        assert not service.requests
    finally:
        first.dispose()

    second = _Harness(
        durable_url,
        holder="second",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="denied",
        policy=ask,
    )
    try:
        script = _scripted_model([[{"content": "verified", "tool_calls": None}]])
        backend, request = setup(second, script)
        resumed = backend.submit(request)
        assert resumed.run_ref == receipt.run_ref
        for _ in range(400):
            status = backend.get_run(resumed.run_ref)
            if status.state in (RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED):
                break
            await asyncio.sleep(0.05)
        assert status.state is RunState.SUCCEEDED, status.detail_ns
        assert status.detail_ns["final_text"] == "verified"
        assert status.detail_ns["model_calls"] == 3
        assert status.detail_ns["usage"] == {
            "prompt_tokens": 30,
            "completion_tokens": 6,
            "total_tokens": 36,
            "model_calls": 3,
        }
        assert len(script.calls) == 1
        assert any("continuation_feedback" in str(m.get("content")) for m in script.calls[0])
        assert len(second.store.get_task_state(second.task_ref).extra["continuation"]["attempts"]) == 1
        assert not service.requests
    finally:
        second.dispose()


async def test_harness_observation_window_survives_lease_takeover(service: WriteService, durable_url: str) -> None:
    """Rebuild the observation window from accepted decisions and durable action receipts."""
    from hecate_deepagents.tools import ToolProposal
    from hecate_durable.harness_progress import DurableHarnessProgress
    from hecate_runtime.agent_controller import NoProgressPolicy
    from hecate_runtime.no_progress import NoProgressLimitError

    task_id = f"progress-{uuid.uuid4().hex[:12]}"
    policy = NoProgressPolicy(limit=2, observations=("web_search",))

    class ReadPort(StubRuntimePort):
        async def tool_execute(self, name, args, context=None):
            return {"result": "unchanged"}

    async def observation(worker: _Harness, call_id: str) -> DurableHarnessProgress:
        gateway = DurableGovernedActionGateway(
            store=worker.store,
            task_ref=worker.task_ref,
            run_ref=worker.run_ref,
            holder=worker.holder,
            lease=worker.lease,
            business_port=ReadPort(),
            tool_side_effects={"web_search": "readonly"},
            input_refs={"no_progress_digest": policy.sha256},
        )
        progress = DurableHarnessProgress(
            store=worker.store, task_ref=worker.task_ref, run_ref=worker.run_ref, lease=worker.lease, policy=policy
        )
        progress.check()
        await gateway.register_batch([ToolProposal(call_id, "web_search", {"query": "same"})])
        ref = await gateway.resolve(call_id)
        assert ref is not None
        assert (await gateway.execute(ref)).status == "succeeded"
        return progress

    first = _Harness(durable_url, holder="first", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    first.submit_task()
    try:
        progress = await observation(first, "first-call")
        progress.check()
    finally:
        first.dispose()
    second = _Harness(durable_url, holder="second", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    try:
        progress = await observation(second, "replacement-id")
        with pytest.raises(NoProgressLimitError) as stopped:
            progress.check()
        assert stopped.value.evidence["consecutive_turns"] == 2
        assert len(second.store.list_run_actions(second.run_backend_ref)) == 2
    finally:
        second.dispose()


@pytest.mark.parametrize("drift", ["policy", "decision"])
async def test_harness_observation_rejects_policy_drift(service: WriteService, durable_url: str, drift: str) -> None:
    """The observation window rejects drift in its task binding or accepted decision."""
    from hecate_deepagents.tools import ToolProposal
    from hecate_durable.harness_progress import DurableHarnessProgress
    from hecate_runtime.accepted_decision import DecisionStoreUnavailableError
    from hecate_runtime.agent_controller import NoProgressPolicy

    worker = _Harness(durable_url, holder="worker", service_url=service.url, task_id="progress-drift", run_id=RUN_ID)
    worker.submit_task()
    policy = NoProgressPolicy(limit=2, observations=("web_search",))

    class ReadPort(StubRuntimePort):
        async def tool_execute(self, name, args, context=None):
            return {"result": "unchanged"}

    try:
        progress = DurableHarnessProgress(
            store=worker.store, task_ref=worker.task_ref, run_ref=worker.run_ref, lease=worker.lease, policy=policy
        )
        progress.check()
        gateway = DurableGovernedActionGateway(
            store=worker.store,
            task_ref=worker.task_ref,
            run_ref=worker.run_ref,
            holder=worker.holder,
            lease=worker.lease,
            business_port=ReadPort(),
            tool_side_effects={"web_search": "readonly"},
            input_refs={"no_progress_digest": "0" * 64 if drift == "decision" else policy.sha256},
        )
        await gateway.register_batch([ToolProposal("read", "web_search", {"query": "same"})])
        action = await gateway.resolve("read")
        assert action is not None
        assert (await gateway.execute(action)).status == "succeeded"
        if drift == "policy":
            block = worker.store.get_task_state(worker.task_ref).extra["harness_no_progress"]
            worker.store.update_task_extra(
                worker.task_ref, {"harness_no_progress": {**block, "policy_sha256": "0" * 64}}, lease=worker.lease
            )
        with pytest.raises(DecisionStoreUnavailableError, match="policy binding|different no-progress policy"):
            progress.check()
        assert len(worker.store.list_run_actions(worker.run_backend_ref)) == 1
        assert not service.requests
    finally:
        worker.dispose()


@pytest.mark.parametrize("historical_class", ["readonly", "unknown"])
async def test_harness_observation_rejects_historical_unknown_ledger(
    service: WriteService, durable_url: str, historical_class: str
) -> None:
    """A host's read-only registry cannot upgrade an old unknown ledger receipt."""
    from hecate_deepagents.tools import ToolProposal
    from hecate_durable.harness_progress import DurableHarnessProgress
    from hecate_runtime.accepted_decision import DecisionStoreUnavailableError
    from hecate_runtime.agent_controller import NoProgressPolicy

    worker = _Harness(durable_url, holder="worker", service_url=service.url, task_id="old-intent", run_id=RUN_ID)
    worker.submit_task()
    policy = NoProgressPolicy(limit=2, observations=("query_inventory",))
    readonly = ("query_inventory",)
    observed: list[dict[str, Any]] = []

    class ReadPort(StubRuntimePort):
        async def tool_execute(self, name, args, context=None):
            observed.append(args)
            return {"result": "unchanged"}

    try:
        progress = DurableHarnessProgress(
            store=worker.store,
            task_ref=worker.task_ref,
            run_ref=worker.run_ref,
            lease=worker.lease,
            policy=policy,
            readonly_tools=readonly,
        )
        progress.check()
        gateway = DurableGovernedActionGateway(
            store=worker.store,
            task_ref=worker.task_ref,
            run_ref=worker.run_ref,
            holder=worker.holder,
            lease=worker.lease,
            business_port=ReadPort(),
            tool_side_effects={"query_inventory": historical_class},
            input_refs={"no_progress_digest": policy.sha256},
        )
        await gateway.register_batch([ToolProposal("old-call", "query_inventory", {"sku": "same"})])
        action = await gateway.resolve("old-call")
        assert action is not None
        assert (await gateway.execute(action)).status == "succeeded"
        with pytest.raises(DecisionStoreUnavailableError, match="ledger identity|read-only action"):
            progress.check()
        actions = worker.store.list_run_actions(worker.run_backend_ref)
        assert len(actions) == 1
        assert actions[0]["intent"]["side_effect_class"] == "unknown"
        assert observed == [{"sku": "same"}]
        assert not service.requests
    finally:
        worker.dispose()


async def test_approval_wait_releases_and_a_new_worker_resumes_once(service: WriteService, durable_url: str) -> None:
    """B13/B14 + 实验一: pause → release → approve → fresh worker → one write."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(durable_url, holder="worker-a", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        # Turn 1 proposes the write; the pause ends the run before any turn 2.
        result_a = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result_a.status == "paused", result_a.error
        assert result_a.wait and result_a.wait["wait_kind"] == "approval"
        assert worker_a.waits, "the durable wait record was persisted"
        execution_id = worker_a.waits[0]["execution_id"]
        assert worker_a.port.dispatches == [], "no dispatch while approval is pending"
        assert service.requests == [], "the downstream saw nothing"
    finally:
        worker_a.dispose()

    # The approval is granted; worker B is a fresh process over the same file.
    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
    )
    try:
        result_b = await worker_b.adapter_with_model(_scripted_model([_final_chunks()])).run(
            None, run_id=RUN_ID, resume=True
        )
        assert result_b.status == "succeeded", result_b.error
        assert len(service.requests) == 1, "the downstream received exactly one write request"
        assert len(worker_b.port.dispatches) == 1
        recovery = worker_b.store.recovery(execution_id or "")
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "succeeded"
    finally:
        worker_b.dispose()


async def test_write_effective_receipt_lost_blocks_redispatch_and_stays_visible(
    service: WriteService, durable_url: str
) -> None:
    """B09/实验三A: written downstream, receipt lost → 0 re-dispatches, evidence visible."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",  # no approval wait: dispatch straight through
    )
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        service.drop_responses = True
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped", result.error
        assert len(service.requests) == 1, "the downstream write took effect exactly once"
        execution_id = original_execution_id(worker_a)
    finally:
        worker_a.dispose()

    # A successor worker re-derives the run facts and must NOT re-dispatch.
    worker_b = _Harness(durable_url, holder="worker-b", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    try:
        service.drop_responses = False
        result_b = await worker_b.adapter_with_model(_scripted_model([_final_chunks()])).run(
            None, run_id=RUN_ID, resume=True
        )
        assert result_b.status == "stopped", "an unknown outcome must not resume into a re-dispatch"
        assert "needs review" in (result_b.error or ""), result_b.error
        assert len(service.requests) == 1, "the downstream still saw exactly one request"
        recovery = worker_b.store.recovery(execution_id or "")
        assert recovery.state.value == "outcome_unknown"
        assert recovery.pending_reconciliation is True
    finally:
        worker_b.dispose()


async def test_revoked_approval_blocks_new_actions_and_keeps_evidence(service: WriteService, durable_url: str) -> None:
    """B27: 撤权后阻断新动作，原始未知写入保留对账证据."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",  # dispatch straight through into the fault window
    )
    worker_a.submit_task()
    try:
        service.drop_responses = True
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped"
        assert len(service.requests) == 1
    finally:
        worker_a.dispose()

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="denied",
    )
    try:
        service.drop_responses = False
        result_b = await worker_b.adapter_with_model(_scripted_model([_final_chunks()])).run(
            None, run_id=RUN_ID, resume=True
        )
        assert result_b.status == "stopped", "a revoked principal cannot resume the chain"
        assert len(service.requests) == 1, "no new write after revocation"
    finally:
        worker_b.dispose()


@pytest.mark.parametrize(
    ("approval", "install_gate", "persist_wait", "reason"),
    [
        (None, False, True, "requires a host approval gate"),
        (None, True, False, "approval wait recorder is unavailable"),
        ("unexpected", True, True, "approval gate returned an invalid verdict"),
    ],
)
async def test_invalid_approval_assembly_cannot_dispatch(
    service: WriteService,
    durable_url: str,
    approval: str | None,
    install_gate: bool,
    persist_wait: bool,
    reason: str,
) -> None:
    """Require an explicit approver verdict or a recorded wait."""

    async def ask(_tool: str, _arguments: dict[str, Any], _step_id: str) -> str:
        return "ask"

    worker = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=f"task-{uuid.uuid4().hex[:12]}",
        run_id=RUN_ID,
        approval=approval,
        policy=ask,
        install_approval_gate=install_gate,
        persist_wait=persist_wait,
    )
    worker.submit_task()
    try:
        result = await worker.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "Ship A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped", result.error
        assert reason in (result.error or "")
        assert service.requests == []
        assert worker.waits == []
    finally:
        worker.dispose()


@pytest.mark.parametrize("case", ["wrong_digest", "revoked", "expired", "unavailable"])
async def test_invalid_durable_approval_never_reaches_tool_dispatch(service, durable_url, monkeypatch, case):
    """Current ledger failures and rejected judgments must never fall back to approval."""
    from hecate_deepagents.tools import OutcomeUnknownBlockError, ToolProposal
    from hecate_durable.storage.models import LocalApprovalRow
    from hecate_runtime.action_ledger import tool_arguments_digest
    from sqlalchemy import update

    args = {"order_id": "A-1"}
    worker = _Harness(
        durable_url,
        holder="worker",
        service_url=service.url,
        task_id=f"task-{uuid.uuid4().hex[:12]}",
        run_id=RUN_ID,
        approval="approved",
    )
    worker.submit_task()
    try:
        await worker.gateway.register_batch([ToolProposal("c1", "ship_order", args)])
        ref = await worker.gateway.resolve("c1")
        assert ref is not None
        approval_ref = f"harness:{ISSUER}:{RUN_ID}:{ref.execution_id}"
        worker.store.record_local_approval(
            approval_ref,
            tool_name="ship_order",
            arguments_digest="wrong" if case == "wrong_digest" else tool_arguments_digest(args),
            judgment="approved",
            decided_by="operator",
            task_ref=f"{ISSUER}:{worker.task_ref.id}",
        )
        if case in ("revoked", "expired"):
            with worker.store.session_factory() as session, session.begin():
                changes = {"revoked": True} if case == "revoked" else {"expires_at": "2000-01-01T00:00:00+00:00"}
                session.execute(
                    update(LocalApprovalRow).where(LocalApprovalRow.approval_ref == approval_ref).values(**changes)
                )
            outcome = await worker.gateway.execute(ref)
            assert outcome.status == "failed"
        else:
            if case == "unavailable":

                def unavailable(_ref):
                    raise RuntimeError("ledger unavailable")

                monkeypatch.setattr(worker.store, "read_local_approval", unavailable)
            with pytest.raises(OutcomeUnknownBlockError):
                await worker.gateway.execute(ref)
        assert service.requests == []
        assert worker.port.dispatches == []
    finally:
        worker.dispose()


async def test_restored_batch_rechecks_current_policy(service: WriteService, durable_url: str) -> None:
    """An approval cannot authorize dispatch after the live policy denies it."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(durable_url, holder="worker-a", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    worker_a.submit_task()
    try:
        paused = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "Ship A-1"}], run_id=RUN_ID
        )
        assert paused.status == "paused", paused.error
    finally:
        worker_a.dispose()

    policy_checks: list[str] = []

    async def deny(tool: str, _arguments: dict[str, Any], _step_id: str) -> str:
        policy_checks.append(tool)
        return "deny"

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        policy=deny,
    )
    try:
        await worker_b.adapter_with_model(_scripted_model([_final_chunks()])).run(None, run_id=RUN_ID, resume=True)
        assert policy_checks == ["ship_order"]
        assert service.requests == []
        assert worker_b.port.dispatches == []
    finally:
        worker_b.dispose()


async def test_stale_worker_cannot_commit_or_dispatch_after_lease_takeover(
    service: WriteService, durable_url: str
) -> None:
    """B28: after another worker takes the lease, the stale token is refused."""
    from hecate_runtime.accepted_decision import AcceptedAction, AcceptedDecisionRecord

    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(durable_url, holder="worker-a", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    worker_a.submit_task()
    try:
        # Worker A's lease lapses (worker death); worker B takes over and
        # worker A's token is now stale.
        assert worker_a.store.leases.release(task_dispatch_lease_key(ISSUER, task_id), "worker-a")
        lease_b = worker_a.store.leases.acquire(
            task_dispatch_lease_key(ISSUER, task_id), holder="worker-b", ttl_seconds=900
        )
        assert lease_b is not None and lease_b.fencing_token > worker_a.lease.fencing_token
        decisions = SqlAcceptedDecisionStore(worker_a.store)
        record = AcceptedDecisionRecord(
            run_ref=worker_a.run_ref,
            decision_step_id="turn-stale",
            accepted_output={"surface": "probe"},
            actions=(
                AcceptedAction(
                    action_key="act-stale",
                    tool="ship_order",
                    arguments={"order_id": "A-1"},
                    side_effect_class="non_idempotent_write",
                ),
            ),
        )
        stale_ownership = worker_a.gateway._ownership  # worker-a's old fence
        with pytest.raises(StaleDecisionFenceError):
            await decisions.commit(record, stale_ownership)
        assert service.requests == [], "a stale worker cannot dispatch business writes"
    finally:
        worker_a.dispose()


async def _corrupt_all_checkpoints(store: SqlDurableStore) -> None:
    """Simulate losing/corrupting every persisted reasoning checkpoint."""
    from hecate_durable.storage.models import HarnessCheckpointRow
    from sqlalchemy import update

    def tamper() -> None:
        with store.session_factory() as session, session.begin():
            session.execute(
                update(HarnessCheckpointRow).values(body={"checkpoint_type": "json", "checkpoint_payload": "broken"})
            )

    await asyncio.to_thread(tamper)


async def test_recovering_a_committed_batch_restores_missing_original_references(service, durable_url):
    """Restore action identity when the first worker stopped just after decision commit."""
    from hecate_deepagents.tools import ToolProposal

    task_id = f"task-{uuid.uuid4().hex[:12]}"
    first = _Harness(durable_url, holder="worker-a", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    first.submit_task()
    try:
        await first.gateway.register_batch([ToolProposal("c1", "ship_order", {"order_id": "A-1"})])
        execution_id = original_execution_id(first)
        await asyncio.to_thread(first.store.update_task_extra, first.task_ref, {"harness_pending_actions": {}})
    finally:
        first.dispose()

    second = _Harness(durable_url, holder="worker-b", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    try:
        refs = await second.gateway.recover_pending_batch()
        assert refs["c1"].execution_id == execution_id
        state = await asyncio.to_thread(second.store.get_task_state, second.task_ref)
        assert state.extra["harness_pending_actions"][execution_id]["status"] == "committed"
        assert service.requests == []
    finally:
        second.dispose()


async def test_successor_run_adopts_original_write_after_checkpoint_loss(
    service: WriteService, durable_url: str
) -> None:
    """§8.2 实验三A (P0): checkpoint corrupted → successor adopts the original action.

    The downstream write took effect once before the receipt was lost; the
    successor run re-proposes the same write from a fresh conversation. The
    pending original-action reference is adopted and re-validated, the
    ledger's unknown outcome blocks any re-dispatch, and the operator keeps
    seeing the SAME original ledger record.
    """
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        service.drop_responses = True
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped", result.error
        assert len(service.requests) == 1, "the original write took effect exactly once"
        execution_id = original_execution_id(worker_a)
        # The durable original-action reference is on the task record.
        state = await asyncio.to_thread(worker_a.store.get_task_state, worker_a.task_ref)
        pending = (state.extra or {}).get("harness_pending_actions") or {}
        assert execution_id in pending, "the unresolved action persisted a durable reference"
        assert pending[execution_id]["run_ref"] == {"issuer_domain": ISSUER, "run_id": RUN_ID}
    finally:
        worker_a.dispose()

    # Checkpoint corrupted/lost; a successor worker generation re-proposes
    # the same write from a fresh conversation.
    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        await _corrupt_all_checkpoints(worker_b.store)
        service.drop_responses = False
        result_b = await worker_b.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result_b.status == "stopped", "an unknown original outcome must block the successor"
        assert len(service.requests) == 1, "recovery re-dispatch must be 0"
        assert len(worker_b.port.dispatches) == 0, "no business dispatch reached the port again"
        recovery = await asyncio.to_thread(worker_b.store.recovery, execution_id or "")
        assert recovery.state.value == "outcome_unknown"
        assert recovery.pending_reconciliation is True
        # The operator view keeps the SAME original ledger record.
        state_b = await asyncio.to_thread(worker_b.store.get_task_state, worker_b.task_ref)
        pending_b = (state_b.extra or {}).get("harness_pending_actions") or {}
        assert execution_id in pending_b
    finally:
        worker_b.dispose()


async def test_revoked_successor_blocked_and_original_record_kept(service: WriteService, durable_url: str) -> None:
    """§8.2 实验三B (P0): 撤权组 — revocation blocks new actions, evidence kept."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        service.drop_responses = True
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped"
        assert len(service.requests) == 1
        execution_id = original_execution_id(worker_a)
    finally:
        worker_a.dispose()

    async def revoked(_tool: str, _arguments: dict[str, Any], _step_id: str) -> str:
        return "deny"

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="denied",
        policy=revoked,
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        await _corrupt_all_checkpoints(worker_b.store)
        service.drop_responses = False
        result_b = await worker_b.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result_b.status == "stopped", "a revoked principal cannot resume the chain"
        assert len(service.requests) == 1, "no new write after revocation"
        recovery = await asyncio.to_thread(worker_b.store.recovery, execution_id or "")
        assert recovery.state.value == "outcome_unknown"
        assert recovery.pending_reconciliation is True
    finally:
        worker_b.dispose()


async def test_successor_adopts_never_dispatched_action_and_fires_once(service: WriteService, durable_url: str) -> None:
    """P0 positive path: a paused (never-dispatched) original write is adopted.

    After re-validating task, tenant, original execution id, arguments and
    the current lease, the successor dispatches it ONCE under the ORIGINAL
    stable execution id and the durable reference is settled.
    """
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="pending",  # the original run pauses before any dispatch
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        paused = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert paused.status == "paused", paused.error
        assert service.requests == [], "nothing dispatched while approval is pending"
        execution_id = worker_a.waits[0]["execution_id"]
        state = await asyncio.to_thread(worker_a.store.get_task_state, worker_a.task_ref)
        pending = (state.extra or {}).get("harness_pending_actions") or {}
        assert pending.get(execution_id, {}).get("status") == "paused"
    finally:
        worker_a.dispose()

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        # Fresh successor conversation on its own thread; adoption anchors on
        # the durable original-action reference, not on any checkpoint.
        successor_thread = f"{RUN_ID}-s2"
        result_b = await worker_b.adapter_with_model(_scripted_model([_proposal_chunks("c2"), _final_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=successor_thread
        )
        assert result_b.status == "succeeded", result_b.error
        assert len(service.requests) == 1, "the adopted write dispatched exactly once"
        assert len(worker_b.port.dispatches) == 1
        recovery = await asyncio.to_thread(worker_b.store.recovery, execution_id)
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "succeeded"
        # The durable reference stays as settled history for future receipt
        # reuse (B25) — never removed.
        state_b = await asyncio.to_thread(worker_b.store.get_task_state, worker_b.task_ref)
        pending_b = (state_b.extra or {}).get("harness_pending_actions") or {}
        assert pending_b.get(execution_id, {}).get("status") == "succeeded"
    finally:
        worker_b.dispose()


async def test_cross_workspace_adoption_is_refused(service: WriteService, durable_url: str) -> None:
    """A pending reference from another tenant is never adopted."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    try:
        service.drop_responses = True
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped"
        assert len(service.requests) == 1
    finally:
        worker_a.dispose()

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-2",  # foreign tenant
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        service.drop_responses = False
        result_b = await worker_b.adapter_with_model(_scripted_model([_proposal_chunks("c2"), _final_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=f"{RUN_ID}-foreign"
        )
        assert result_b.status == "stopped", result_b
        assert len(service.requests) == 1
        assert worker_b.port.dispatches == []
        recovery = await asyncio.to_thread(worker_b.store.recovery, original_execution_id(worker_a))
        assert recovery.state.value == "outcome_unknown"
        assert recovery.pending_reconciliation is True
    finally:
        worker_b.dispose()


async def _repoint_task_linkage(store: SqlDurableStore, task_ref: BackendRef, successor_run_id: str) -> None:
    """Move the durable task row's run linkage to a successor run."""
    from hecate_durable.storage.models import TaskStateRow
    from sqlalchemy import update

    def repoint() -> None:
        with store.session_factory() as session, session.begin():
            session.execute(
                update(TaskStateRow)
                .where(
                    TaskStateRow.task_issuer == task_ref.issuer_domain,
                    TaskStateRow.task_id == task_ref.id,
                )
                .values(run_issuer=ISSUER, run_id=successor_run_id)
            )

    await asyncio.to_thread(repoint)


def successor_thread_id(successor_run: str) -> str:
    """A fresh reasoning thread for the successor conversation."""
    return f"{successor_run}-thread"


@pytest.mark.parametrize("current_policy", ["allow", "deny"])
async def test_different_linkage_successor_reuses_confirmed_receipt(
    service: WriteService, durable_url: str, current_policy: str
) -> None:
    """B25 on a DIFFERENT durable successor run: the confirmed receipt replays.

    The durable task row is re-pointed to the successor run; the adopted
    action is settled, so the successor reuses the recorded receipt
    read-only — the downstream sees no second request and no second write.
    """
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    successor_run = f"{RUN_ID}-link2"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks(), _final_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "succeeded", result.error
        assert len(service.requests) == 1
        execution_id = original_execution_id(worker_a)
        await _repoint_task_linkage(worker_a.store, worker_a.task_ref, successor_run)
    finally:
        worker_a.dispose()

    async def policy(_tool: str, _arguments: dict[str, Any], _step_id: str) -> str:
        return current_policy

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=successor_run,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
        policy=policy,
    )
    try:
        model = _scripted_model([_proposal_chunks("c9"), _final_chunks()])
        result_b = await worker_b.adapter_with_model(model).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=successor_thread_id(successor_run)
        )
        assert result_b.status == "succeeded", result_b.error
        tool_results = [str(m["content"]) for m in model.calls[-1] if m.get("role") == "tool"]
        assert tool_results
        assert any("SHP-1" in content for content in tool_results) is (current_policy == "allow")
        assert len(service.requests) == 1, "the confirmed write is never repeated"
        assert worker_b.port.dispatches == [], "receipt reuse is read-only"
        recovery = await asyncio.to_thread(worker_b.store.recovery, execution_id or "")
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "succeeded"
    finally:
        worker_b.dispose()


async def test_different_linkage_successor_keeps_pending_reconciliation(
    service: WriteService, durable_url: str
) -> None:
    """B26 on a DIFFERENT durable successor run: the unknown write stays pending."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    successor_run = f"{RUN_ID}-link3"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    execution_id: str | None = None
    try:
        service.drop_responses = True
        result = await worker_a.adapter_with_model(_scripted_model([_proposal_chunks()])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert result.status == "stopped"
        assert len(service.requests) == 1
        execution_id = original_execution_id(worker_a)
        await _repoint_task_linkage(worker_a.store, worker_a.task_ref, successor_run)
    finally:
        worker_a.dispose()

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=successor_run,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        service.drop_responses = False
        result_b = await worker_b.adapter_with_model(_scripted_model([_proposal_chunks("c7")])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=successor_thread_id(successor_run)
        )
        assert result_b.status == "stopped", "an unknown original write must block the successor"
        assert "needs review" in (result_b.error or ""), (
            "the indeterminate outcome replays the ledger's needs-review stop"
        )
        assert len(service.requests) == 1, "re-dispatch stays 0"
        recovery = await asyncio.to_thread(worker_b.store.recovery, execution_id or "")
        assert recovery.state.value == "outcome_unknown"
        assert recovery.pending_reconciliation is True
    finally:
        worker_b.dispose()


async def test_two_process_governed_recovery_experiments(
    service: WriteService, durable_url: str, tmp_path: Any
) -> None:
    """P1 acceptance: real subprocesses close the platform-wait and Offload loops.

    实验一 with real processes: worker A (subprocess) pauses on approval;
    the operator judgment persists in the durable run record; worker B
    (subprocess) claims the wait transactionally, consumes the judgment
    once and completes with the durable 补件 supplement appended after the
    original history; a concurrent duplicate resume is refused. 实验二
    slice: an independent subprocess offloads a large governed result into
    the REAL local object storage with managed compaction usage, and
    another subprocess re-reads it under per-access authorization with
    digest and source-marker verification.
    """
    import subprocess
    import sys as sys_module
    from pathlib import Path

    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_durable.storage.models import Base as DurableBase

    from hecate.contracts.execution.durable import TaskLifecycleState

    worker = Path(__file__).resolve().with_name("_xproc_worker.py")
    object_root = (tmp_path / "objects").as_posix()

    def launch(role: str, extra: dict[str, Any]) -> dict[str, Any]:
        cfg = {
            "role": role,
            "durable_url": durable_url,
            "service_url": service.url,
            "task_id": task_id,
            "run_id": RUN_ID,
            "holder": f"holder-{role}-{uuid.uuid4().hex[:6]}",
            "workspace": "ws-1",
            "idempotency_key": "idem-xproc-2" if role in ("submit_pause", "resume") else f"idem-{role}-1",
            "object_root": object_root,
            "result_path": (tmp_path / f"result-{role}-{uuid.uuid4().hex[:6]}.json").as_posix(),
            **extra,
        }
        cfg_path = (tmp_path / f"cfg-{role}-{uuid.uuid4().hex[:6]}.json").as_posix()
        with open(cfg_path, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle)
        completed = subprocess.run(
            [sys_module.executable, str(worker), role, cfg_path],
            capture_output=True,
            cwd=worker.parents[2],
            timeout=180,
        )
        if completed.returncode != 0:
            stderr_tail = completed.stderr.decode("utf-8", errors="replace")[-1500:]
            raise AssertionError(f"worker {role} failed rc={completed.returncode}: {stderr_tail}")
        stderr_tail = completed.stderr.decode("utf-8", errors="replace")[-1200:]
        if stderr_tail.strip():
            import sys as _sys

            print(f"[{role} stderr] {stderr_tail}", file=_sys.stderr)
        with open(cfg["result_path"], encoding="utf-8") as handle:
            return json.load(handle)

    def launch_raw(role: str, extra: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """Launch a worker whose exit code is part of the experiment (crash injection)."""
        cfg = {
            "role": role,
            "durable_url": durable_url,
            "service_url": service.url,
            "task_id": task_id,
            "run_id": RUN_ID,
            "holder": f"holder-{role}-{uuid.uuid4().hex[:6]}",
            "workspace": "ws-1",
            "idempotency_key": "idem-xproc-2" if role in ("submit_pause", "resume") else f"idem-{role}-1",
            "object_root": object_root,
            "result_path": (tmp_path / f"result-{role}-{uuid.uuid4().hex[:6]}.json").as_posix(),
            **extra,
        }
        cfg_path = (tmp_path / f"cfg-{role}-{uuid.uuid4().hex[:6]}.json").as_posix()
        with open(cfg_path, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle)
        completed = subprocess.run(
            [sys_module.executable, str(worker), role, cfg_path],
            capture_output=True,
            cwd=worker.parents[2],
            timeout=180,
        )
        payload = None
        result_file = Path(cfg["result_path"])
        if result_file.exists():
            with open(result_file, encoding="utf-8") as handle:
                payload = json.load(handle)
        return completed.returncode, payload

    task_id = f"task-{uuid.uuid4().hex[:12]}"

    # ---- 实验一: pause → durable judgment → subprocess resume ----
    parent_store = SqlDurableStore(durable_url)
    DurableBase.metadata.create_all(parent_store.engine)
    parent_records = attach_harness_run_record_store(parent_store)
    try:
        task_ref = BackendRef(RefKind.TASK, ISSUER, task_id)
        run_backend_ref = BackendRef(RefKind.RUN, ISSUER, RUN_ID)
        parent_store.submit_task(
            key=IdempotencyKey(
                key="idem-xproc-2",
                subject="subject-1",
                workspace="ws-1",
                request_digest="d" * 32,
            ),
            task_ref=task_ref,
            run_ref=run_backend_ref,
            input_payload={"messages": [{"role": "user", "content": "发货 A-1"}]},
        )
        parent_store.apply_task_state(task_ref, TaskLifecycleState.RUNNING)

        result_a = launch("submit_pause", {})
        assert result_a["state"] == "paused", result_a
        assert service.requests == [], "no dispatch while approval is pending"
        paused_ref = result_a["run_ref"]

        # The operator judgment persists in the APPROVAL LEDGER (consumed-once
        # by the action's original execution id) — not in a test list.
        durable = parent_records.load_by_idempotency_key_sync("idem-xproc-2", "ws-1")
        assert durable is not None and durable["state"] == "paused"
        wait = durable.get("wait") or {}
        execution_id = wait.get("execution_id") or ""
        assert execution_id, "the paused wait carries the original action identity"
        parent_store.record_local_approval(
            f"harness:{ISSUER}:{RUN_ID}:{execution_id}",
            tool_name=wait.get("tool") or "ship_order",
            arguments_digest=wait.get("arguments_digest") or "",
            judgment="approved",
            decided_by="operator",
            task_ref=f"{ISSUER}:{task_id}",
        )

        # 补件: the durable input revision is recorded while paused — the
        # platform receive path needs its PROVIDE_INPUT command receipt.
        from datetime import UTC, datetime

        from hecate.contracts.execution.durable import CommandState, ControlCommandKind, ControlCommandRecord
        from hecate.contracts.execution.durable import TaskLifecycleState as LifecycleState

        assert parent_store.get_task_state(task_ref).lifecycle_state is LifecycleState.RUNNING
        for order, supplement_text in enumerate(["补件一：收件人改为李四。", "补件二：加急配送。"], start=1):
            supplement_command = f"cmd-supplement-{order}-{uuid.uuid4().hex[:8]}"
            parent_store.record(
                ControlCommandRecord(
                    command_id=supplement_command,
                    kind=ControlCommandKind.PROVIDE_INPUT,
                    issuer="operator",
                    task_ref=task_ref,
                    issued_at=datetime.now(UTC).isoformat(),
                    state=CommandState.REQUESTED,
                    run_ref=run_backend_ref,
                    payload={"messages": [{"role": "user", "content": supplement_text}]},
                    payload_schema_ref="hecate.provide_input/0",
                )
            )
            parent_store.record_live_input_revision(
                task_ref,
                command_id=supplement_command,
                content={"messages": [{"role": "user", "content": supplement_text}]},
            )
        del supplement_command

        lease_key = task_dispatch_lease_key(ISSUER, task_id)
        crashed = parent_store.leases.acquire(lease_key, holder="crashed-resumer", ttl_seconds=900)
        assert crashed is not None
        claimed = parent_records.claim_resume_sync(paused_ref["id"], lease=crashed)
        assert claimed is not None and claimed["state"] == "resuming"
        assert parent_store.leases.release(lease_key, crashed.holder, fencing_token=crashed.fencing_token)
        result_b = launch(
            "resume",
            {
                "turns": [
                    [
                        {"content": "订单已发货。", "tool_calls": None},
                        {
                            "content": None,
                            "tool_calls": None,
                            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                        },
                        {"content": None, "tool_calls": None, "finish_reason": "stop"},
                    ],
                    [
                        {"content": "补件一已处理。", "tool_calls": None},
                        {
                            "content": None,
                            "tool_calls": None,
                            "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8},
                        },
                        {"content": None, "tool_calls": None, "finish_reason": "stop"},
                    ],
                    [
                        {"content": "补件二已处理。", "tool_calls": None},
                        {
                            "content": None,
                            "tool_calls": None,
                            "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
                        },
                        {"content": None, "tool_calls": None, "finish_reason": "stop"},
                    ],
                ]
            },
        )
        assert result_b["state"] == "succeeded", {
            "result": result_b,
            "requests": service.requests,
        }
        assert result_b["run_ref"] == paused_ref, "the ORIGINAL run continues across processes"
        gate_dump = {
            "verdicts": result_b.get("gate_verdicts"),
            "calls": result_b.get("call_records"),
            "model_inputs": result_b.get("model_inputs"),
            "reason": result_b.get("reason"),
        }
        assert len(service.requests) == 1, (
            f"exactly one downstream write request: {json.dumps(gate_dump, ensure_ascii=False, default=str)[:9000]}"
        )
        assert result_b["usage"] is not None
        gate_dump = {
            "verdicts": result_b.get("gate_verdicts"),
            "calls": result_b.get("call_records"),
            "model_inputs": result_b.get("model_inputs"),
            "reason": result_b.get("reason"),
            "checkpoints": result_b.get("checkpoint_dump"),
            "latest_messages": result_b.get("latest_tuple_messages"),
            "latest_pending": result_b.get("latest_tuple_pending"),
        }
        assert any("A-1" in json.dumps(turn, ensure_ascii=False) for turn in result_b.get("model_inputs") or []), (
            f"the recovered checkpoint state reached the model: "
            f"{json.dumps(gate_dump, ensure_ascii=False, default=str)[:9000]}"
        )

        # 补件 ordering: each durable supplement is consumed ONCE, in order —
        # the follow-up turns hold the receipt, then 补件一, then 补件二.
        model_turns = result_b["model_inputs"]
        assert len(model_turns) >= 3, f"expected phase-1 + two supplement turns, got {len(model_turns)}"
        supplement_turn_texts = []
        for turn in model_turns[1:]:
            contents = [str(m.get("content")) for m in turn]
            supplement_turn_texts.append(" | ".join(c for c in contents if "补件" in c))
        assert any("补件一" in blob for blob in supplement_turn_texts), supplement_turn_texts
        assert any("补件二" in blob for blob in supplement_turn_texts), supplement_turn_texts
        first_supplement_turn = next(i for i, blob in enumerate(supplement_turn_texts) if "补件一" in blob)
        second_supplement_turn = next(i for i, blob in enumerate(supplement_turn_texts) if "补件二" in blob)
        assert first_supplement_turn < second_supplement_turn, "supplements bind in durable order"
        supplement_index = next(i for i, c in enumerate(contents) if "补件" in c)
        receipt_index = next((i for i, c in enumerate(contents) if "shipment_id" in c or "SHP-1" in c), None)
        assert receipt_index is not None and supplement_index > receipt_index, contents

        # A duplicate resume after completion replays the ORIGINAL receipt
        # (same run, same received_at) without a second dispatch.
        parent_records_read = attach_harness_run_record_store(parent_store)
        record = parent_records_read.load_by_idempotency_key_sync("idem-xproc-2", "ws-1")
        assert record is not None and record["state"] == "succeeded"
    finally:
        parent_store.dispose()

    # ---- 实验二: compaction → offload → kill → recover → authorized reads ----
    # Both sides run in INDEPENDENT SUBPROCESSES sharing the durable SQLite
    # file, the loopback downstream and the real local object storage root.
    # Worker A submits with managed compaction (a billed managed summarizer
    # call rides the same model path as normal calls), the large governed
    # receipt offloads before context/checkpoints, and the run pauses on the
    # second action's approval. Worker B claims the resume from a fresh
    # process, replays the settled receipt, completes the run, extracts the
    # offloaded reference from the RECOVERED checkpoint state and reads the
    # object with per-access authorization, digest and source markers.
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    offload_run_id = f"{RUN_ID}-off"
    parent_store = SqlDurableStore(durable_url)
    DurableBase.metadata.create_all(parent_store.engine)
    try:
        baseline_requests = len(service.requests)
        result_a = launch(
            "offload_submit",
            {
                "run_id": offload_run_id,
                "idempotency_key": "idem-off-1",
                "approval": "approved",
                "pause_on_second": True,
                "compaction": True,
                "offload_threshold": 64,
            },
        )
        assert result_a["state"] == "paused", result_a
        assert len(service.requests) == baseline_requests + 1, "only the first write completes before the pause"
        call_records = result_a["call_records"]
        assert any(call["summarize"] for call in call_records), "the managed summarizer did not run"
        assert result_a["usage"]["total_tokens"] >= 13, "summarizer usage must reach managed billing"

        # The second action's approval is granted after the handoff.
        durable = parent_records.load_by_idempotency_key_sync("idem-off-1", "ws-1")
        assert durable is not None and durable["state"] == "paused"
        wait = durable.get("wait") or {}
        paused_execution = wait.get("execution_id") or ""
        assert paused_execution, "the paused wait carries the original action identity"
        parent_store.record_local_approval(
            f"harness:{ISSUER}:{offload_run_id}:{paused_execution}",
            tool_name=wait.get("tool") or "ship_order",
            arguments_digest=wait.get("arguments_digest") or "",
            judgment="approved",
            decided_by="operator",
            task_ref=f"{ISSUER}:{task_id}",
        )

        result_b = launch(
            "offload_resume",
            {
                "run_id": offload_run_id,
                "idempotency_key": "idem-off-1",
                "approval": "approved",
                "compaction": True,
                "offload_threshold": 64,
            },
        )
        assert result_b["state"] == "succeeded", result_b
        assert result_b["run_ref"] == result_a["run_ref"], "the run is continuous across processes"
        assert len(service.requests) == baseline_requests + 2, (
            "the approved second write dispatches once in the resumed worker"
        )

        # The reference is recovered FROM THE CHECKPOINT: worker B's resumed
        # model input (restored state) holds the offloaded receipt.
        reference = json.loads(_first_offload_reference(result_b))
        assert reference["offloaded"] is True
        assert reference["source_scopes"] == ["crm:write"]
        assert reference["untrusted_data"] is True

        result_verify = launch(
            "offload_verify",
            {
                "run_id": offload_run_id,
                "idempotency_key": "idem-off-1",
                "reference": reference,
                "revoke_reads": False,
            },
        )
        assert result_verify["reads"] == 2, "authorization is re-checked on every read"
        assert result_verify["digest_ok"] is True

        # ---- 实验三: two IDENTICAL originals across processes.
        # Worker A dispatches the first identical write (settled receipt) and
        # pauses on the second (pending). The successor subprocess re-proposes
        # the SAME write twice: the unresolved pause dispatches once under its
        # own approval; the settled receipt replays. The revoked group flips
        # the pending twin's ledger row — the proposal refuses, zero writes.
        def _proposal_turn(call_id: str) -> list[dict[str, Any]]:
            return [
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "ship_order", "arguments": '{"order_id": "A-1"}'},
                        }
                    ],
                    "finish_reason": "tool_calls",
                }
            ]

        def _answer_turn(text: str) -> list[dict[str, Any]]:
            return [
                {"content": text, "tool_calls": None},
                {"content": None, "tool_calls": None, "finish_reason": "stop"},
            ]

        for group, revoke in (("authorized", False), ("revoked", True)):
            group_task = f"task-{uuid.uuid4().hex[:12]}"
            group_run = f"{RUN_ID}-two-{group[:3]}"
            group_idem = f"idem-two-{group}"
            writes_before_group = len(service.requests)
            result_a3 = launch(
                "submit_pause",
                {
                    "task_id": group_task,
                    "run_id": group_run,
                    "idempotency_key": group_idem,
                    "approve_then_pause": True,
                    "turns": [_proposal_turn("c1"), _proposal_turn("c2")],
                },
            )
            assert result_a3["state"] == "paused", result_a3
            assert len(service.requests) == writes_before_group + 1, (
                "worker A dispatched only the first identical write before pausing"
            )
            durable3 = parent_records.load_by_idempotency_key_sync(group_idem, "ws-1")
            assert durable3 is not None and durable3["state"] == "paused"
            wait3 = durable3.get("wait") or {}
            pending_execution = wait3.get("execution_id") or ""
            assert pending_execution, "the paused wait carries the pending twin's identity"
            parent_store.record_local_approval(
                f"harness:{ISSUER}:{group_run}:{pending_execution}",
                tool_name=wait3.get("tool") or "ship_order",
                arguments_digest=wait3.get("arguments_digest") or "",
                judgment="approved",
                decided_by="operator",
                task_ref=f"{ISSUER}:{group_task}",
            )
            if revoke:
                from hecate_durable.storage.models import LocalApprovalRow as _ApprovalRow
                from sqlalchemy import update as _sa_update

                with parent_store.session_factory() as session, session.begin():
                    session.execute(
                        _sa_update(_ApprovalRow)
                        .where(_ApprovalRow.approval_ref == f"harness:{ISSUER}:{group_run}:{pending_execution}")
                        .values(revoked=True)
                    )

            result_s = launch(
                "resume",
                {
                    "task_id": group_task,
                    "run_id": group_run,
                    "idempotency_key": group_idem,
                    "adopt_original_run": group_run,
                    "approval": "approved",
                    "turns": [_proposal_turn("p1"), _proposal_turn("p2"), _answer_turn("两单都已处理。")],
                },
            )
            assert result_s["state"] == "succeeded", result_s
            assert result_s["run_ref"] == result_a3["run_ref"], "the successor keeps the original run identity"
            expected_writes = writes_before_group + 1 + (0 if revoke else 1)
            assert len(service.requests) == expected_writes, (
                f"{group} group: the revoked twin never dispatches; the authorized twin exactly once"
            )
            assert result_s["dispatches"] == (0 if revoke else 1)

            # Operator reconciliation view over the durable references: the
            # settled twin keeps its receipt and binding; the pending twin's
            # outcome follows its own approval row (dispatched or revoked).
            task_state3 = parent_store.get_task_state(BackendRef(RefKind.TASK, ISSUER, group_task))
            refs_view = (task_state3.extra or {}).get("harness_pending_actions") or {}
            entry_p1 = next((e for e in refs_view.values() if e.get("bound_call_id") == "p1"), None)
            entry_p2 = next((e for e in refs_view.values() if e.get("bound_call_id") == "p2"), None)
            assert entry_p1 is not None and entry_p2 is not None, refs_view
            assert entry_p2["status"] == "succeeded", "the settled twin's receipt replay stays settled"
            if revoke:
                assert entry_p1["status"] != "succeeded", "the revoked twin stays explicitly unresolved"
            else:
                assert entry_p1["status"] == "succeeded"
                row_pending = parent_store.read_local_approval(f"harness:{ISSUER}:{group_run}:{pending_execution}")
                assert row_pending is not None and row_pending["consumed_by"] == pending_execution
            row_check = parent_store.read_local_approval(f"harness:{ISSUER}:{group_run}:{pending_execution}")
            assert row_check is not None
            if revoke:
                assert row_check["revoked"] is True

        # ---- 实验四: worker exit AFTER binding — durable delivery continues.
        # The resume worker binds both supplements, persists the durable
        # delivery progress, then hard-exits (fault injection) before the
        # first delivery / between the two deliveries. A fresh worker must
        # deliver both supplements in order, each exactly once.
        for crash_mode, injected_flag in (
            ("before_journal", "crash_before_delivery_journal"),
            ("after_bind", "crash_after_bind"),
            ("between", "crash_between_supplements"),
            ("commit_gap", "crash_in_commit_gap"),
            ("commit_gap_paused", "crash_in_commit_gap"),
        ):
            crash_task = f"task-{uuid.uuid4().hex[:12]}"
            crash_run = f"{RUN_ID}-crash-{crash_mode}"
            crash_idem = f"idem-crash-{crash_mode}"
            writes_before_crash = len(service.requests)
            result_a4 = launch(
                "submit_pause",
                {
                    "task_id": crash_task,
                    "run_id": crash_run,
                    "idempotency_key": crash_idem,
                },
            )
            assert result_a4["state"] == "paused", result_a4
            assert len(service.requests) == writes_before_crash, (
                "paused before any dispatch; the write happens on resume"
            )
            durable4 = parent_records.load_by_idempotency_key_sync(crash_idem, "ws-1")
            wait4 = (durable4 or {}).get("wait") or {}
            crash_execution = wait4.get("execution_id") or ""
            assert crash_execution
            parent_store.record_local_approval(
                f"harness:{ISSUER}:{crash_run}:{crash_execution}",
                tool_name=wait4.get("tool") or "ship_order",
                arguments_digest=wait4.get("arguments_digest") or "",
                judgment="approved",
                decided_by="operator",
                task_ref=f"{ISSUER}:{crash_task}",
            )
            from datetime import UTC as _UTC
            from datetime import datetime as _datetime

            from hecate.contracts.execution.durable import CommandState as _CommandState
            from hecate.contracts.execution.durable import ControlCommandKind as _CommandKind
            from hecate.contracts.execution.durable import ControlCommandRecord as _CommandRecord

            crash_task_ref = BackendRef(RefKind.TASK, ISSUER, crash_task)
            crash_run_ref = BackendRef(RefKind.RUN, ISSUER, crash_run)
            supplement_texts = ["补件A：收件人改为王五。", "补件B：加急配送。"]
            if crash_mode in ("between", "commit_gap"):
                # Distinct platform revisions may carry the same message body.
                supplement_texts[1] = supplement_texts[0]
            for order, supplement_text in enumerate(supplement_texts, start=1):
                command_id = f"cmd-crash-{crash_mode}-{order}-{uuid.uuid4().hex[:8]}"
                parent_store.record(
                    _CommandRecord(
                        command_id=command_id,
                        kind=_CommandKind.PROVIDE_INPUT,
                        issuer="operator",
                        task_ref=crash_task_ref,
                        issued_at=_datetime.now(_UTC).isoformat(),
                        state=_CommandState.REQUESTED,
                        run_ref=crash_run_ref,
                        payload={"messages": [{"role": "user", "content": supplement_text}]},
                        payload_schema_ref="hecate.provide_input/0",
                    )
                )
                parent_store.record_live_input_revision(
                    crash_task_ref,
                    command_id=command_id,
                    content={"messages": [{"role": "user", "content": supplement_text}]},
                )

            crash_dump_path = (tmp_path / f"crash-dump-{crash_mode}.json").as_posix()
            crash_cfg = {
                "task_id": crash_task,
                "run_id": crash_run,
                "idempotency_key": crash_idem,
                "holder": "crash-worker-b1",
                injected_flag: True,
                "crash_dump_path": crash_dump_path,
                "turns": (
                    [_answer_turn("原动作已处理。"), _proposal_turn("supplement-call")]
                    if crash_mode == "commit_gap_paused"
                    else [_answer_turn("补件A已处理。"), _answer_turn("补件B已处理。")]
                ),
            }
            crash_rc, _crash_payload = launch_raw("resume", crash_cfg)
            assert crash_rc == 9, f"injected worker exit expected, rc={crash_rc}"

            # The crashed worker's dispatch lease is reclaimed (operator or
            # TTL) before the fresh worker takes the run over.
            parent_store.leases.release(task_dispatch_lease_key(ISSUER, crash_task), "crash-worker-b1")

            # The durable delivery progress survives the exit: both bound,
            # delivered exactly as far as the injected exit allows.
            durable_b1 = parent_records.load_by_idempotency_key_sync(crash_idem, "ws-1")
            progress = ((durable_b1 or {}).get("detail") or {}).get("input_delivery") or {}
            if crash_mode == "before_journal":
                assert not progress
                task_ref = BackendRef(RefKind.TASK, ISSUER, crash_task)
                revisions = parent_store.list_input_revisions_with_delivery(task_ref)
                assert len(revisions) == 2 and all(row["effective_turn"] is not None for row in revisions), revisions
                bound_ids = [row["revision_id"] for row in revisions]
            else:
                bound_ids = [entry.get("revision_id") for entry in progress.get("bound") or []]
                assert len(bound_ids) == 2 and all(bound_ids), f"both supplements bound durably: {progress}"
                expected_delivered = [bound_ids[0]] if crash_mode == "between" else []
                assert progress.get("delivered") == expected_delivered, progress
            crash_dump = json.loads(Path(crash_dump_path).read_text(encoding="utf-8"))
            assert crash_dump["dispatches"] == 1, "the injected exit happens after the single governed write"

            continuation_turns = (
                [_answer_turn("补件A已处理。"), _answer_turn("补件B已处理。")]
                if crash_mode in ("before_journal", "after_bind")
                else [_answer_turn("补件B已处理。")]
            )
            result_b4 = launch(
                "resume",
                {
                    "task_id": crash_task,
                    "run_id": crash_run,
                    "idempotency_key": crash_idem,
                    "turns": continuation_turns,
                },
            )
            expected_writes = writes_before_crash + 1
            if crash_mode == "commit_gap_paused":
                assert result_b4["state"] == "paused", result_b4
                assert result_b4["model_inputs"] == []
                assert len(service.requests) == expected_writes
                paused_record = parent_records.load_by_idempotency_key_sync(crash_idem, "ws-1")
                assert paused_record is not None
                pending_wait = paused_record["wait"]
                assert pending_wait["execution_id"] != crash_execution
                parent_store.record_local_approval(
                    f"harness:{ISSUER}:{crash_run}:{pending_wait['execution_id']}",
                    tool_name="ship_order",
                    arguments_digest=pending_wait["arguments_digest"],
                    judgment="approved",
                    decided_by="operator",
                    task_ref=f"{ISSUER}:{crash_task}",
                )
                result_b4 = launch(
                    "resume",
                    {
                        "task_id": crash_task,
                        "run_id": crash_run,
                        "idempotency_key": crash_idem,
                        "turns": [_answer_turn("补件A已处理。"), _answer_turn("补件B已处理。")],
                    },
                )
                expected_writes += 1
            assert result_b4["state"] == "succeeded", result_b4
            assert result_b4["run_ref"] == result_a4["run_ref"], "the ORIGINAL run continues across the crash"
            assert len(service.requests) == expected_writes, "each approved action writes once"

            # Both supplements reached the model IN ORDER, each delivered
            # exactly once across the two worker generations.
            continuation_inputs = result_b4["model_inputs"]
            delivered_user_texts = [
                str(turn[-1].get("content")) for turn in continuation_inputs if turn and turn[-1].get("role") == "user"
            ]
            if crash_mode in ("before_journal", "after_bind"):
                assert delivered_user_texts == supplement_texts, delivered_user_texts
                assert len(continuation_inputs) == 2, "both supplements delivered in the fresh worker"
            else:
                # ``between``: the first supplement's journal write landed; the
                # fresh worker delivers only the second. ``commit_gap``: the
                # journal write was missed, but the SDK checkpoint already
                # holds the first supplement — recovery verifies it from the
                # checkpoint's revision ID and completes that turn WITHOUT
                # re-submitting the input, then delivers the second once.
                assert delivered_user_texts == [supplement_texts[1]], delivered_user_texts
                expected_model_calls = 2 if crash_mode == "commit_gap_paused" else 1
                assert len(continuation_inputs) == expected_model_calls, crash_mode
                crashed_user_texts = [
                    str(turn[-1].get("content"))
                    for turn in crash_dump["model_inputs"]
                    if turn and turn[-1].get("role") == "user"
                ]
                assert crashed_user_texts == [supplement_texts[0]], (
                    "the first supplement was delivered exactly once by the crashed worker"
                )
            durable_final = parent_records.load_by_idempotency_key_sync(crash_idem, "ws-1")
            final_progress = ((durable_final or {}).get("detail") or {}).get("input_delivery") or {}
            assert final_progress.get("delivered") == bound_ids, final_progress

    finally:
        parent_store.dispose()


def _first_offload_reference(result: Any) -> str:
    """Extract the persisted offload reference JSON from a run result."""

    if hasattr(result, "events"):
        candidates = [event.get("content") for event in result.events or []]
    else:
        candidates = [
            message.get("content") for model_input in result.get("model_inputs") or [] for message in model_input
        ]
    for content in candidates:
        if content is not None and '"offloaded"' in str(content):
            return str(content)
    raise AssertionError("no offload reference reached the model")


async def test_adopted_original_actions_bind_one_to_one(service, durable_url):
    """P0: two identical proposals bind to distinct identities; extras refuse.

    The recovery successor proposes the same write twice (identical
    arguments, new call ids) and once with changed arguments: the first
    proposal adopts the pending original action, the duplicate and the
    conflicting-arguments proposal are refused WITHOUT registering new
    actions — the ledger keeps one identity per logical action.
    """
    from hecate_deepagents.tools import ToolProposal

    task_id = f"task-{uuid.uuid4().hex[:12]}"
    first = _Harness(durable_url, holder="worker-a", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    first.submit_task()
    original_execution: str | None = None
    try:
        await first.gateway.register_batch([ToolProposal("c1", "ship_order", {"order_id": "A-1"})])
        original_execution = original_execution_id(first)
    finally:
        first.dispose()

    second = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        refs = await second.gateway.recover_pending_batch()
        step_id = refs["c1"].decision_step_id

        # Three proposals: duplicate, duplicate, changed arguments.
        proposals = [
            ToolProposal("p1", "ship_order", {"order_id": "A-1"}),
            ToolProposal("p2", "ship_order", {"order_id": "A-1"}),
            ToolProposal("p3", "ship_order", {"order_id": "B-2"}),
        ]
        adopted = []
        for proposal in proposals:
            ref = await second.gateway._match_pending_original(proposal)  # noqa: SLF001
            adopted.append(ref)

        assert adopted[0] is not None and adopted[0].execution_id == original_execution
        assert adopted[1] is None, "the duplicate proposal cannot adopt the same action twice"
        assert adopted[2] is None, "changed arguments cannot adopt or register during recovery"
        assert service.requests == [], "refused proposals never dispatch"

        # The successor run has NO new decision rows: nothing was registered.
        decisions = await asyncio.to_thread(
            second.gateway._decisions.list_run_sync,  # noqa: SLF001
            RunRef(issuer_domain=ISSUER, run_id=f"{RUN_ID}-s"),
        )
        assert decisions == []
        state = await asyncio.to_thread(second.store.get_task_state, second.task_ref)
        pending = (state.extra or {}).get("harness_pending_actions") or {}
        assert pending[original_execution]["status"] == "committed"
        assert step_id.startswith("turn-")
    finally:
        second.dispose()


async def _two_identical_originals(durable_url: str, service_url: str) -> tuple[str, str, str]:
    """Worker A with two IDENTICAL writes: the first settles, the second pauses."""
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    gate_calls = {"n": 0}

    async def approve_then_pause(_view: dict[str, Any]) -> str:
        gate_calls["n"] += 1
        return "approved" if gate_calls["n"] == 1 else "pending"

    worker = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service_url,
        task_id=task_id,
        run_id=RUN_ID,
        workspace_id="ws-1",
    )
    worker.gateway._approval_gate = approve_then_pause  # noqa: SLF001 — test-injected gate
    worker.submit_task()
    try:
        paused = await worker.adapter_with_model(_scripted_model([_proposal_chunks("c1"), _proposal_chunks("c2")])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
        )
        assert paused.status == "paused", paused.error
        assert len(worker.port.dispatches) == 1, "exactly the first identical write dispatched"

        from hecate_runtime.accepted_action_step import execution_id_for_action

        settled_ids: list[str] = []
        pending_ids: list[str] = []
        for record in SqlAcceptedDecisionStore(worker.store).list_run_sync(worker.run_ref):
            execution_id = execution_id_for_action(
                worker.run_ref, record.decision_step_id, record.actions[0].action_key
            )
            recovery = await asyncio.to_thread(worker.store.recovery, execution_id)
            (settled_ids if recovery.last_outcome is not None else pending_ids).append(execution_id)
        assert len(settled_ids) == 1 and len(pending_ids) == 1, (settled_ids, pending_ids)
        return task_id, settled_ids[0], pending_ids[0]
    finally:
        worker.dispose()


async def test_two_identical_originals_keep_own_approval_and_receipt(service: WriteService, durable_url: str) -> None:
    """P1 gate 1: two same-tool same-arguments originals bind correctly.

    The successor's identical proposals resolve one-to-one by LEDGER STATE —
    the unresolved pause first (dispatch under its own approval), the settled
    receipt second (replayed, never re-dispatched) — and the durable
    ``bound_call_id`` markers make a replayed successor land on the SAME
    bindings. The operator reconciliation view shows each original action's
    own approval row, receipt and binding.
    """
    from hecate_deepagents.tools import ToolProposal
    from hecate_runtime.action_ledger import tool_arguments_digest

    task_id, settled_id, pending_id = await _two_identical_originals(durable_url, service.url)
    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        result_b = await worker_b.adapter_with_model(
            _scripted_model([_proposal_chunks("p1"), _proposal_chunks("p2"), _final_chunks()])
        ).run([{"role": "user", "content": "发货 A-1"}], run_id=f"{RUN_ID}-s-b")
        assert result_b.status == "succeeded", result_b.error
        # The unresolved pause dispatched ONCE under the successor; the
        # settled original replayed its receipt — never a second write.
        assert len(service.requests) == 2, "each original action dispatched exactly once"
        assert len(worker_b.port.dispatches) == 1, "the successor only fires the unresolved original"

        recovery_settled = await asyncio.to_thread(worker_b.store.recovery, settled_id)
        recovery_pending = await asyncio.to_thread(worker_b.store.recovery, pending_id)
        assert recovery_settled.last_outcome is not None
        assert recovery_pending.last_outcome is not None
        assert recovery_pending.last_outcome.outcome.value == "succeeded"

        # Operator reconciliation view: one approval row per original action,
        # each consumed by ITS OWN invocation binding.
        args_digest = tool_arguments_digest({"order_id": "A-1"})
        row_settled = await asyncio.to_thread(
            worker_b.store.read_local_approval,
            f"harness:{ISSUER}:{RUN_ID}:{settled_id}",
        )
        row_pending = await asyncio.to_thread(
            worker_b.store.read_local_approval,
            f"harness:{ISSUER}:{RUN_ID}:{pending_id}",
        )
        assert row_settled is not None and row_settled["judgment"] == "approved"
        assert row_pending is not None and row_pending["judgment"] == "approved"
        assert row_settled["arguments_digest"] == args_digest
        assert row_pending["consumed_by"] == pending_id
        assert row_settled["consumed_by"] == settled_id

        # Durable one-to-one bindings persisted on the task record.
        state = await asyncio.to_thread(worker_b.store.get_task_state, worker_b.task_ref)
        pending_view = (state.extra or {}).get("harness_pending_actions") or {}
        assert pending_view[settled_id]["bound_call_id"] == "p2"
        assert pending_view[pending_id]["bound_call_id"] == "p1"
        assert pending_view[settled_id]["status"] == "succeeded"
        assert pending_view[pending_id]["status"] == "succeeded"
    finally:
        worker_b.dispose()

    # Replay determinism: a FRESH successor worker (process takeover)
    # re-matching the same call ids lands on the same original actions
    # through the durable markers — never on the wrong twin.
    worker_c = _Harness(
        durable_url,
        holder="worker-c",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        ref_p1 = await worker_c.gateway._match_pending_original(  # noqa: SLF001
            ToolProposal("p1", "ship_order", {"order_id": "A-1"})
        )
        ref_p2 = await worker_c.gateway._match_pending_original(  # noqa: SLF001
            ToolProposal("p2", "ship_order", {"order_id": "A-1"})
        )
        # The first generation's bindings survive its change in ledger state.
        assert ref_p1 is not None and ref_p1.execution_id == pending_id
        assert ref_p2 is not None and ref_p2.execution_id == settled_id
        assert len(service.requests) == 2, "a replay matches but never re-dispatches"
    finally:
        worker_c.dispose()


async def test_revoked_twin_original_refuses_and_keeps_reconciliation_evidence(
    service: WriteService, durable_url: str
) -> None:
    """P1 gate 1 (撤权组): a revoked judgment blocks its own action only.

    The successor's proposal for the pending twin refuses on the revoked
    ledger row; the settled twin still replays its receipt. Zero additional
    business writes, and the reconciliation view keeps the revoked evidence
    with the action left explicitly unresolved.
    """
    from hecate_durable.storage.models import LocalApprovalRow
    from hecate_runtime.action_ledger import tool_arguments_digest
    from sqlalchemy import update

    task_id, settled_id, pending_id = await _two_identical_originals(durable_url, service.url)
    approval_ref = f"harness:{ISSUER}:{RUN_ID}:{pending_id}"
    store_probe = SqlDurableStore(durable_url)
    try:
        store_probe.record_local_approval(
            approval_ref,
            tool_name="ship_order",
            arguments_digest=tool_arguments_digest({"order_id": "A-1"}),
            judgment="approved",
            decided_by="operator",
            task_ref=f"{ISSUER}:{task_id}",
        )
        with store_probe.session_factory() as session, session.begin():
            session.execute(
                update(LocalApprovalRow).where(LocalApprovalRow.approval_ref == approval_ref).values(revoked=True)
            )
    finally:
        store_probe.dispose()

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",  # a live gate cannot override the revoked ledger row
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        result_b = await worker_b.adapter_with_model(
            _scripted_model([_proposal_chunks("p1"), _proposal_chunks("p2"), _final_chunks()])
        ).run([{"role": "user", "content": "发货 A-1"}], run_id=f"{RUN_ID}-s-b")
        assert result_b.status == "succeeded", result_b.error
        assert len(service.requests) == 1, "the revoked original never dispatches; only the settled receipt replays"
        assert len(worker_b.port.dispatches) == 0

        state = await asyncio.to_thread(worker_b.store.get_task_state, worker_b.task_ref)
        pending_view = (state.extra or {}).get("harness_pending_actions") or {}
        assert pending_view[settled_id]["status"] == "succeeded"
        assert pending_view[pending_id]["status"] != "succeeded", "the revoked twin stays explicitly unresolved"
        row = await asyncio.to_thread(worker_b.store.read_local_approval, approval_ref)
        assert row is not None and row["revoked"] is True
    finally:
        worker_b.dispose()


async def test_approval_retry_reuses_consumed_decision(service: WriteService, durable_url: str) -> None:
    """P1 gate 2: a consumed-once judgment is reused by the SAME action only.

    The operator's approved (and consumed) row arbitrates the retry of the
    same original action without consulting the host gate again; the second
    (settled) twin replays its receipt. A different action without its own
    durable row can never borrow the consumed binding — the approval ref
    embeds the original execution id.
    """
    from hecate_runtime.action_ledger import tool_arguments_digest

    task_id, settled_id, pending_id = await _two_identical_originals(durable_url, service.url)
    approval_ref = f"harness:{ISSUER}:{RUN_ID}:{pending_id}"
    store_probe = SqlDurableStore(durable_url)
    try:
        store_probe.record_local_approval(
            approval_ref,
            tool_name="ship_order",
            arguments_digest=tool_arguments_digest({"order_id": "A-1"}),
            judgment="approved",
            decided_by="operator",
            task_ref=f"{ISSUER}:{task_id}",
        )
    finally:
        store_probe.dispose()

    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="denied",  # only actions WITHOUT a durable row may consult it
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        assert worker_b.store.consume_local_approval(
            approval_ref,
            task_ref=worker_b.task_ref,
            tool_name="ship_order",
            arguments_digest=tool_arguments_digest({"order_id": "A-1"}),
            consumed_by=pending_id,
            lease=worker_b.lease,
        )
        result_b = await worker_b.adapter_with_model(
            _scripted_model([_proposal_chunks("p1"), _proposal_chunks("p2"), _final_chunks()])
        ).run([{"role": "user", "content": "发货 A-1"}], run_id=f"{RUN_ID}-s-b")
        assert result_b.status == "succeeded", result_b.error
        assert len(service.requests) == 2, "the consumed judgment reused → the pending twin dispatched once"
        assert len(worker_b.port.dispatches) == 1
        recovery = await asyncio.to_thread(worker_b.store.recovery, pending_id)
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "succeeded"

        state = await asyncio.to_thread(worker_b.store.get_task_state, worker_b.task_ref)
        pending_view = (state.extra or {}).get("harness_pending_actions") or {}
        assert pending_view[pending_id]["status"] == "succeeded"
        row = await asyncio.to_thread(worker_b.store.read_local_approval, approval_ref)
        assert row is not None and row["consumed_by"] == pending_id, "the binding survives the retry unchanged"
    finally:
        worker_b.dispose()


async def test_approval_consumed_by_another_invocation_blocks_dispatch(service, durable_url):
    """An approved row bound to another consumer is unusable."""
    from hecate_deepagents.tools import OutcomeUnknownBlockError, ToolProposal
    from hecate_durable.storage.models import LocalApprovalRow
    from hecate_runtime.action_ledger import tool_arguments_digest
    from sqlalchemy import update

    args = {"order_id": "A-1"}
    worker = _Harness(
        durable_url,
        holder="worker",
        service_url=service.url,
        task_id=f"task-{uuid.uuid4().hex[:12]}",
        run_id=RUN_ID,
        approval="approved",
    )
    worker.submit_task()
    try:
        await worker.gateway.register_batch([ToolProposal("c1", "ship_order", args)])
        ref = await worker.gateway.resolve("c1")
        assert ref is not None
        approval_ref = f"harness:{ISSUER}:{RUN_ID}:{ref.execution_id}"
        worker.store.record_local_approval(
            approval_ref,
            tool_name="ship_order",
            arguments_digest=tool_arguments_digest(args),
            judgment="approved",
            decided_by="operator",
            task_ref=f"{ISSUER}:{worker.task_ref.id}",
        )
        with worker.store.session_factory() as session, session.begin():
            session.execute(
                update(LocalApprovalRow)
                .where(LocalApprovalRow.approval_ref == approval_ref)
                .values(consumed_by_invocation_id="different-invocation")
            )
        with pytest.raises(OutcomeUnknownBlockError):
            await worker.gateway.execute(ref)
        assert service.requests == []
    finally:
        worker.dispose()


async def test_true_successor_run_adopts_by_platform_identity(service: WriteService, durable_url: str) -> None:
    """P1 (round 6, gate 1): a TRUE successor Run (new run id) takes over.

    The platform relinks the task to the successor Run; the successor's
    rebuilt SDK session proposes NEW call ids. Matching anchors on the
    platform-saved action identity — the explicit original-action
    references in committed order — never on call ids: the unresolved twin
    dispatches under its own approval, the settled twin replays its
    receipt, a replay with yet another call-id set lands on the same
    bindings, and downstream writes stay exactly two.
    """
    from hecate_deepagents.tools import ToolProposal

    task_id, settled_id, pending_id = await _two_identical_originals(durable_url, service.url)
    successor_run = f"{RUN_ID}-s-true"

    relink_store = SqlDurableStore(durable_url)
    try:
        from hecate_durable.contracts.durable import TaskLifecycleState as _Lifecycle

        relink_store.apply_task_state(
            BackendRef(RefKind.TASK, ISSUER, task_id),
            _Lifecycle.RUNNING,
            event_run_ref=BackendRef(RefKind.RUN, ISSUER, successor_run),
        )
        linkage = relink_store.run_for_task(BackendRef(RefKind.TASK, ISSUER, task_id))
        assert linkage is not None and linkage.id == successor_run, "the platform relinked the task"
    finally:
        relink_store.dispose()

    worker_b = _Harness(
        durable_url,
        holder="successor-b",
        service_url=service.url,
        task_id=task_id,
        run_id=successor_run,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        from hecate_runtime.accepted_decision import DecisionOwnership, DecisionValidationError

        original = BackendRef(RefKind.RUN, ISSUER, RUN_ID)
        ordinary_hook = SqlActionLedgerHook(
            worker_b.store,
            task_ref=worker_b.task_ref,
            run_ref=original,
            holder=worker_b.lease.holder,
            lease=worker_b.lease,
        )
        ownership = DecisionOwnership(worker_b.lease.lease_key, worker_b.lease.fencing_token, worker_b.lease.holder)
        with pytest.raises(DecisionValidationError, match="does not own the requested Run"):
            await ordinary_hook.validate_accepted_dispatch(
                run_ref=RunRef(issuer_domain=ISSUER, run_id=RUN_ID), ownership=ownership, execution_id=pending_id
            )

        result_b = await worker_b.adapter_with_model(
            _scripted_model([_proposal_chunks("p1"), _proposal_chunks("p2"), _final_chunks()])
        ).run([{"role": "user", "content": "发货 A-1"}], run_id=successor_run)
        assert result_b.status == "succeeded", result_b.error
        assert len(service.requests) == 2, "each original action dispatched exactly once"
        assert len(worker_b.port.dispatches) == 1, "only the unresolved twin dispatches under the successor"

        state = await asyncio.to_thread(worker_b.store.get_task_state, worker_b.task_ref)
        pending_view = (state.extra or {}).get("harness_pending_actions") or {}
        assert pending_view[pending_id]["bound_call_id"] == "p1"
        assert pending_view[settled_id]["bound_call_id"] == "p2"
        assert pending_view[pending_id]["status"] == "succeeded"
        assert pending_view[settled_id]["status"] == "succeeded"

        row_pending = await asyncio.to_thread(
            worker_b.store.read_local_approval, f"harness:{ISSUER}:{RUN_ID}:{pending_id}"
        )
        row_settled = await asyncio.to_thread(
            worker_b.store.read_local_approval, f"harness:{ISSUER}:{RUN_ID}:{settled_id}"
        )
        assert row_pending is not None and row_pending["consumed_by"] == pending_id
        assert row_settled is not None and row_settled["consumed_by"] == settled_id
    finally:
        worker_b.dispose()

    # Call-id CHANGE: a replayed successor rebuild mints q1/q2 — the
    # previous generation's bound_call_id must not exclude either original.
    worker_c = _Harness(
        durable_url,
        holder="successor-c",
        service_url=service.url,
        task_id=task_id,
        run_id=successor_run,
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        ref_q1 = await worker_c.gateway._match_pending_original(  # noqa: SLF001
            ToolProposal("q1", "ship_order", {"order_id": "A-1"})
        )
        ref_q2 = await worker_c.gateway._match_pending_original(  # noqa: SLF001
            ToolProposal("q2", "ship_order", {"order_id": "A-1"})
        )
        # Both twins are settled now. Their persisted adoption order keeps
        # the same associations even though the SDK supplied fresh ids.
        assert ref_q1 is not None and ref_q1.execution_id == pending_id
        assert ref_q2 is not None and ref_q2.execution_id == settled_id
        assert len(service.requests) == 2, "a new-call-id replay never re-dispatches"
        state_c = await asyncio.to_thread(worker_c.store.get_task_state, worker_c.task_ref)
        view_c = (state_c.extra or {}).get("harness_pending_actions") or {}
        assert view_c[pending_id]["bound_call_id"] == "q1"
        assert view_c[settled_id]["bound_call_id"] == "q2"
    finally:
        worker_c.dispose()


async def test_true_successor_keeps_unknown_outcome_evidence(service: WriteService, durable_url: str) -> None:
    """P1 (round 6, gate 1, unknown outcomes): evidence survives takeovers.

    The successor dispatches the unresolved twin but the downstream response
    is lost — the action stays outcome-unknown with pending reconciliation.
    The NEXT successor (another relink, new call ids) replays the evidence
    without re-dispatching; nothing is ever rewritten into success.
    """
    from hecate_deepagents.tools import ToolProposal

    task_id, settled_id, pending_id = await _two_identical_originals(durable_url, service.url)
    first_successor = f"{RUN_ID}-s1"
    relink_store = SqlDurableStore(durable_url)
    try:
        from hecate_durable.contracts.durable import TaskLifecycleState as _Lifecycle

        relink_store.apply_task_state(
            BackendRef(RefKind.TASK, ISSUER, task_id),
            _Lifecycle.RUNNING,
            event_run_ref=BackendRef(RefKind.RUN, ISSUER, first_successor),
        )
    finally:
        relink_store.dispose()

    worker_b = _Harness(
        durable_url,
        holder="successor-b",
        service_url=service.url,
        task_id=task_id,
        run_id=first_successor,
        approval="approved",
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        service.drop_responses = True
        await worker_b.adapter_with_model(_scripted_model([_proposal_chunks("p1")])).run(
            [{"role": "user", "content": "发货 A-1"}], run_id=first_successor
        )
        service.drop_responses = False
        recovery = await asyncio.to_thread(worker_b.store.recovery, pending_id)
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "unknown"
        assert recovery.pending_reconciliation is True
    finally:
        worker_b.dispose()

    second_successor = f"{RUN_ID}-s2"
    relink_store = SqlDurableStore(durable_url)
    try:
        from hecate_durable.contracts.durable import TaskLifecycleState as _Lifecycle

        relink_store.apply_task_state(
            BackendRef(RefKind.TASK, ISSUER, task_id),
            _Lifecycle.RUNNING,
            event_run_ref=BackendRef(RefKind.RUN, ISSUER, second_successor),
        )
    finally:
        relink_store.dispose()

    async def allow_receipt(_tool: str, _args: dict[str, Any], _step: str) -> str:
        return "allow"

    worker_c = _Harness(
        durable_url,
        holder="successor-c",
        service_url=service.url,
        task_id=task_id,
        run_id=second_successor,
        policy=allow_receipt,
        workspace_id="ws-1",
        adopt_original_run=RunRef(issuer_domain=ISSUER, run_id=RUN_ID),
    )
    try:
        ref_first = await worker_c.gateway._match_pending_original(  # noqa: SLF001
            ToolProposal("q1", "ship_order", {"order_id": "A-1"})
        )
        ref_second = await worker_c.gateway._match_pending_original(  # noqa: SLF001
            ToolProposal("q2", "ship_order", {"order_id": "A-1"})
        )
        # The indeterminate original keeps the first adoption occurrence.
        assert ref_first is not None and ref_first.execution_id == pending_id
        assert ref_second is not None and ref_second.execution_id == settled_id
        outcome_settled = await worker_c.gateway.execute(ref_second)
        assert outcome_settled.status == "succeeded", outcome_settled.content
        # The indeterminate twin blocks with its needs-review evidence —
        # the chain never continues over an unknown outcome.
        import pytest as _pytest
        from hecate_deepagents.tools import OutcomeUnknownBlockError as _Blocked

        with _pytest.raises(_Blocked) as blocked:
            await worker_c.gateway.execute(ref_first)
        assert "needs review" in str(blocked.value)
        # Two downstream writes total: worker A's settled write plus the
        # unknown twin's write (its response was lost — the write MAY have
        # landed, which is exactly why the outcome is indeterminate). No
        # THIRD write may ever appear.
        assert len(service.requests) == 2, "the indeterminate twin is never re-dispatched"

        recovery_unknown = await asyncio.to_thread(worker_c.store.recovery, pending_id)
        assert recovery_unknown.last_outcome is not None
        assert recovery_unknown.last_outcome.outcome.value == "unknown"
        assert recovery_unknown.pending_reconciliation is True
    finally:
        worker_c.dispose()


async def test_resume_claim_is_taken_over_by_a_newer_lease_generation(service, durable_url):
    """P1: a claimant that dies mid-resume is replaced by the newer lease.

    Worker A claims the paused run (lease generation 1) and exits without
    completing. After the lease lapses, worker B's newer generation
    takes over the stuck claim; the same generation is refused.
    """
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker = _Harness(durable_url, holder="worker-a", service_url=service.url, task_id=task_id, run_id=RUN_ID)
    worker.submit_task()
    lease_key = task_dispatch_lease_key(ISSUER, task_id)
    try:
        records = attach_harness_run_record_store(worker.store)
        records.save_sync(
            run_id=RUN_ID,
            idempotency_key="idem-takeover",
            workspace_id="ws-1",
            state="paused",
            binding_digest=None,
            config_digest=None,
            request_snapshot={"thread_ref": RUN_ID, "task_ref": worker.task_ref.to_dict()},
            wait=None,
            detail={},
        )

        lease_a = worker.lease
        claimed_a = records.claim_resume_sync(RUN_ID, lease=lease_a)
        assert claimed_a is not None and claimed_a["state"] == "resuming"

        # Same generation replay: refused.
        assert records.claim_resume_sync(RUN_ID, lease=lease_a) is None

        # The lease lapses and a new generation takes over.
        assert worker.store.leases.release(lease_key, "worker-a")
        lease_b = worker.store.leases.acquire(lease_key, holder="worker-b", ttl_seconds=900)
        assert lease_b is not None and lease_b.fencing_token > lease_a.fencing_token
        wrong_key = task_dispatch_lease_key(ISSUER, "different-task")
        wrong_task_lease = worker.store.leases.acquire(wrong_key, holder="unrelated", ttl_seconds=900)
        assert wrong_task_lease is not None
        assert records.claim_resume_sync(RUN_ID, lease=wrong_task_lease) is None
        assert records.claim_resume_sync(RUN_ID, lease=lease_a) is None
        claimed_b = records.claim_resume_sync(RUN_ID, lease=lease_b)
        assert claimed_b is not None, "a newer lease generation takes over the stuck claim"
        assert claimed_b["detail"]["resume_holder"] == "worker-b"
        assert claimed_b["detail"]["resume_lease_token"] == lease_b.fencing_token
    finally:
        worker.dispose()


async def test_backend_resume_reentry_with_a_rebuilt_host(service: WriteService, durable_url: str) -> None:
    """P1 rework: the cross-process resume entry is durable, not in-memory.

    The first worker pauses on an approval callback. A newly assembled
    backend in the same process resumes by idempotency key and reuses the
    completed run on a subsequent submission. The callback approves one write.
    Configuration drift and foreign workspaces are refused.
    """
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    from hecate.contracts.execution.request import ExecutionRequest
    from hecate.core.composition.deepagents import (
        assemble_deepagents_config,
        create_deepagents_backend,
    )
    from hecate.execution.backend import ExecutionBackendError
    from hecate.execution.backend import RunState as RunStateEnum
    from tests.test_execution.conftest import SAMPLES_DIR, load_sample

    sample_path = SAMPLES_DIR / "requests" / "submit-minimal.json"

    task_id = f"task-{uuid.uuid4().hex[:12]}"
    worker_a = _Harness(
        durable_url,
        holder="worker-a",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="pending",
        workspace_id="ws-1",
    )
    worker_a.submit_task()
    request_data: dict[str, Any] = {}
    try:
        backend_a = create_deepagents_backend(
            durable_mode=True,
            run_record_store=attach_harness_run_record_store(worker_a.store),
            workspace_id="ws-1",
        )

        class _PortA:
            llm_invoke_structured = staticmethod(_scripted_model([_proposal_chunks()]))

        config_a = assemble_deepagents_config(
            _PortA(),
            model_config={"model": "authorized/order-model"},
            system_prompt="回答订单问题。",
            checkpoint_store=worker_a.checkpoint_store,
            gateway=worker_a.gateway,
            lease=worker_a.lease,
        )
        data = load_sample(sample_path)
        data["idempotency_key"] = "idem-xproc-1"
        data["task_ref"] = worker_a.task_ref.to_dict()
        data["input"] = {"messages": [{"role": "user", "content": "发货 A-1"}]}
        data["backend_config_ns"] = {"deepagents": config_a}
        request_data = data
        request = ExecutionRequest.from_dict(data)
        receipt_a = backend_a.submit(request)
        duplicate = create_deepagents_backend(
            durable_mode=True,
            run_record_store=attach_harness_run_record_store(worker_a.store),
            workspace_id="ws-1",
        )
        with pytest.raises(ExecutionBackendError) as refused:
            duplicate.submit(request)
        assert refused.value.error.detail_ns["reason"] == "resume_already_claimed"
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            if backend_a.get_run(receipt_a.run_ref).state is RunStateEnum.PAUSED:
                break
            await asyncio.sleep(0.02)
        assert backend_a.get_run(receipt_a.run_ref).state is RunStateEnum.PAUSED
        assert service.requests == [], "no dispatch while approval is pending"
        retained = [{"type": "text_delta", "text": str(index)} for index in range(503)]
        attach_harness_run_record_store(worker_a.store).save_event_tail(
            receipt_a.run_ref.id, retained, next_cursor=len(retained), lease=worker_a.lease
        )
    finally:
        worker_a.dispose()

    # Rebuild the store, gateway, and backend in the same process.
    worker_b = _Harness(
        durable_url,
        holder="worker-b",
        service_url=service.url,
        task_id=task_id,
        run_id=RUN_ID,
        approval="approved",
        workspace_id="ws-1",
    )
    try:
        verdicts: list[str] = []

        async def counting_gate(action_view: dict[str, Any]) -> str:
            verdicts.append(str(action_view.get("tool")))
            return "approved"

        worker_b.gateway._approval_gate = counting_gate  # noqa: SLF001 — test re-wiring
        backend_b = create_deepagents_backend(
            durable_mode=True,
            run_record_store=attach_harness_run_record_store(worker_b.store),
            workspace_id="ws-1",
        )

        class _PortB:
            llm_invoke_structured = staticmethod(_scripted_model([_final_chunks()]))

        config_b = assemble_deepagents_config(
            _PortB(),
            model_config={"model": "authorized/order-model"},
            system_prompt="回答订单问题。",
            checkpoint_store=worker_b.checkpoint_store,
            gateway=worker_b.gateway,
            lease=worker_b.lease,
        )
        replay = backend_b.read_events(receipt_a.run_ref, "2")
        skipped, first_retained, *_ = replay.events
        assert skipped.gap is not None
        assert (skipped.gap.from_sequence, skipped.gap.to_sequence) == (2, 2)
        assert first_retained.source_sequence == 3
        assert first_retained.payload == retained[3]
        assert replay.has_more is True
        last_retained = backend_b.read_events(receipt_a.run_ref, "502")
        assert [event.payload for event in last_retained.events] == retained[502:]
        assert last_retained.next_cursor == "503"
        assert last_retained.has_more is False

        data_b = dict(request_data)
        data_b["backend_config_ns"] = {"deepagents": config_b}
        receipt_b = backend_b.submit(ExecutionRequest.from_dict(data_b))
        deadline = asyncio.get_running_loop().time() + 20
        while asyncio.get_running_loop().time() < deadline:
            state = backend_b.get_run(receipt_b.run_ref).state
            if state in {RunStateEnum.SUCCEEDED, RunStateEnum.FAILED, RunStateEnum.CANCELLED, RunStateEnum.PAUSED}:
                break
            await asyncio.sleep(0.02)
        assert backend_b.get_run(receipt_b.run_ref).state is RunStateEnum.SUCCEEDED, backend_b.get_run(
            receipt_b.run_ref
        ).detail_ns
        assert len(service.requests) == 1, "the downstream received exactly one write request"
        assert verdicts == ["ship_order"], "the approval verdict was consumed exactly once"
        resumed = backend_b.read_events(receipt_b.run_ref, "503")
        assert resumed.events
        assert [event.source_sequence for event in resumed.events] == list(range(503, int(resumed.next_cursor)))
        assert len({event.event_id for event in resumed.events}) == len(resumed.events)
        assert backend_b.read_events(receipt_b.run_ref, resumed.next_cursor).events == ()

        backend_fresh = create_deepagents_backend(
            durable_mode=True,
            run_record_store=attach_harness_run_record_store(worker_b.store),
            workspace_id="ws-1",
        )
        replay = backend_fresh.submit(ExecutionRequest.from_dict(data_b))
        assert replay.run_ref == receipt_a.run_ref == receipt_b.run_ref
        assert replay.received_at == receipt_a.received_at
        assert backend_fresh.get_run(replay.run_ref).state is RunStateEnum.SUCCEEDED
        assert len(service.requests) == 1

        # Free the dispatch lease so the next worker generation can acquire it.
        assert worker_b.store.leases.release(task_dispatch_lease_key(ISSUER, task_id), "worker-b")

        # 配置冻结: a drifted assembly is a version conflict, never a silent upgrade.
        worker_c = _Harness(
            durable_url,
            holder="worker-c",
            service_url=service.url,
            task_id=task_id,
            run_id=RUN_ID,
            approval="approved",
            workspace_id="ws-1",
        )
        try:
            from hecate.execution.backend import ExecutionBackendError

            backend_c = create_deepagents_backend(
                durable_mode=True,
                run_record_store=attach_harness_run_record_store(worker_c.store),
                workspace_id="ws-1",
            )

            class _PortC:
                llm_invoke_structured = staticmethod(_scripted_model([_final_chunks()]))

            config_c = assemble_deepagents_config(
                _PortC(),
                model_config={"model": "authorized/order-model"},
                system_prompt="已漂移的指令。",
                checkpoint_store=worker_c.checkpoint_store,
                gateway=worker_c.gateway,
                lease=worker_c.lease,
            )
            data_c = dict(request_data)
            data_c["backend_config_ns"] = {"deepagents": config_c}
            with pytest.raises(ExecutionBackendError) as conflict:
                backend_c.submit(ExecutionRequest.from_dict(data_c))
            assert conflict.value.error.code.name == "VERSION_CONFLICT"
        finally:
            worker_c.dispose()

        # 跨租户拒绝: a foreign workspace cannot adopt the record.
        assert worker_c.store.leases.release(task_dispatch_lease_key(ISSUER, task_id), "worker-c")
        worker_d = _Harness(
            durable_url,
            holder="worker-d",
            service_url=service.url,
            task_id=task_id,
            run_id=RUN_ID,
            approval="approved",
            workspace_id="ws-2",
        )
        try:
            backend_d = create_deepagents_backend(
                durable_mode=True,
                run_record_store=attach_harness_run_record_store(worker_d.store),
                workspace_id="ws-2",
            )

            class _PortD:
                llm_invoke_structured = staticmethod(_scripted_model([_final_chunks()]))

            config_d = assemble_deepagents_config(
                _PortD(),
                model_config={"model": "authorized/order-model"},
                system_prompt="回答订单问题。",
                checkpoint_store=worker_d.checkpoint_store,
                gateway=worker_d.gateway,
                lease=worker_d.lease,
            )
            data_d = dict(request_data)
            data_d["backend_config_ns"] = {"deepagents": config_d}
            with pytest.raises(Exception) as refused:
                backend_d.submit(ExecutionRequest.from_dict(data_d))
            assert "another workspace" in str(refused.value)
            with pytest.raises(ExecutionBackendError) as lookup_refused:
                backend_d.get_run(receipt_a.run_ref)
            assert lookup_refused.value.error.code.name == "OUTCOME_UNKNOWN"
        finally:
            worker_d.dispose()
    finally:
        worker_b.dispose()
