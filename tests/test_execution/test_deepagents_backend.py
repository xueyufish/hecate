"""DeepAgentsExecutionBackend — six-method contract semantics on the Deep Agents harness.

The shared contract shape is proven by test_backend_contract.py and the
builtin backend; this module covers the Deep-Agents-specific semantics:

- capability declaration (vendor harness, Hecate gateway tool execution);
- missing pre-resolved ``deepagents`` config / messages are rejected;
- submitting with no running event loop is an explicit ``unreachable``;
- a scheduled run reaches SUCCEEDED through the real adapter with a scripted
  managed stream, its events are cursor-resumable without duplicate reads;
- idempotent submit reuses the original receipt, content conflict is refused;
- cancel reports REQUESTED while the applied outcome is observed on the run;
- unknown run references read as outcome_unknown (in-process records).
"""

from __future__ import annotations

import asyncio

import pytest

from hecate.contracts.execution.capabilities import (
    BackendCapabilities,
    CapabilityLevel,
    EnvironmentOwner,
    HarnessOwner,
    ToolExecutionPoint,
)
from hecate.contracts.execution.errors import BackendErrorCode
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.core.composition.deepagents import assemble_deepagents_config, create_deepagents_backend
from hecate.execution.backend import CancelRequestState, ExecutionBackendError, RunState
from hecate.execution.deepagents_backend import DeepAgentsExecutionBackend
from tests.test_execution.conftest import SAMPLES_DIR, load_sample

SAMPLE_REQUEST = SAMPLES_DIR / "requests" / "submit-minimal.json"


def _scripted_stream(*, content: str = "订单已发货。", usage: dict | None = None, tool_calls: list | None = None):
    async def stream(messages, config):
        if tool_calls is not None:
            yield {"content": None, "tool_calls": tool_calls, "finish_reason": "tool_calls"}
            return
        yield {"content": content, "tool_calls": None}
        if usage is not None:
            yield {"content": None, "tool_calls": None, "usage": usage}
        yield {"content": None, "tool_calls": None, "finish_reason": "stop"}

    return stream


def _make_backend() -> DeepAgentsExecutionBackend:
    return create_deepagents_backend()


def _make_request(key: str = "idem-da-001", *, managed_stream=None) -> object:
    data = load_sample(SAMPLE_REQUEST)
    data["idempotency_key"] = key
    data["input"] = {"messages": [{"role": "user", "content": "订单 A-1 到哪了？"}]}
    data["backend_config_ns"] = {
        "deepagents": {
            "managed_stream": managed_stream
            or _scripted_stream(usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}),
            "system_prompt": "回答订单问题。",
        }
    }
    from hecate.contracts.execution.request import ExecutionRequest

    return ExecutionRequest.from_dict(data)


async def _wait_for_terminal(
    backend: DeepAgentsExecutionBackend, run_ref: BackendRef, timeout: float = 15.0
) -> RunState:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        state = backend.get_run(run_ref).state
        if state in {RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED, RunState.PAUSED, RunState.UNKNOWN}:
            return state
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_ref.id} did not reach a terminal state within {timeout}s")


# --- capability declaration -----------------------------------------------------


def test_capabilities_declare_vendor_harness_and_hecate_gateway_tools():
    backend = _make_backend()
    capabilities = backend.describe_capabilities()
    assert isinstance(capabilities, BackendCapabilities)
    assert capabilities.backend_type == "hecate-deepagents"
    assert capabilities.ownership.harness is HarnessOwner.VENDOR
    assert capabilities.ownership.environment is EnvironmentOwner.HECATE
    assert capabilities.ownership.tool_execution is ToolExecutionPoint.HECATE_GATEWAY
    assert capabilities.level_of("cancel") is CapabilityLevel.COOPERATIVE
    assert capabilities.level_of("events_resume") is CapabilityLevel.COOPERATIVE
    assert capabilities.level_of("tool_proxy") is CapabilityLevel.COOPERATIVE
    for unsupported in ("provide_input", "resolve_approval", "pause", "resume", "export_context"):
        assert capabilities.level_of(unsupported) is CapabilityLevel.UNSUPPORTED


# --- submission guards (sync negatives) ------------------------------------------


def test_missing_deepagents_config_is_rejected():
    backend = _make_backend()
    data = load_sample(SAMPLE_REQUEST)
    data["input"] = {"messages": [{"role": "user", "content": "hi"}]}
    data["backend_config_ns"] = {}

    from hecate.contracts.execution.request import ExecutionRequest

    with pytest.raises(ExecutionBackendError) as excinfo:
        backend.submit(ExecutionRequest.from_dict(data))
    assert excinfo.value.error.code is BackendErrorCode.UNSUPPORTED
    assert "platform adapter" in excinfo.value.error.message


def test_missing_messages_is_rejected():
    backend = _make_backend()
    data = load_sample(SAMPLE_REQUEST)
    data["input"] = {}
    data["backend_config_ns"] = {"deepagents": {"managed_stream": _scripted_stream()}}

    from hecate.contracts.execution.request import ExecutionRequest

    with pytest.raises(ExecutionBackendError) as excinfo:
        backend.submit(ExecutionRequest.from_dict(data))
    assert excinfo.value.error.code is BackendErrorCode.UNSUPPORTED


def test_submit_without_running_loop_is_unreachable():
    backend = _make_backend()
    with pytest.raises(ExecutionBackendError) as excinfo:
        backend.submit(_make_request())
    assert excinfo.value.error.code is BackendErrorCode.UNREACHABLE
    with pytest.raises(ExecutionBackendError):
        backend.get_run(BackendRef(kind=RefKind.RUN, issuer_domain="hecate-deepagents", id="nonexistent"))


def test_contract_version_outside_window_is_conflict():
    from dataclasses import replace

    backend = _make_backend()
    request = replace(_make_request(), contract_version="99.0")
    with pytest.raises(ExecutionBackendError) as excinfo:
        backend.submit(request)
    assert excinfo.value.error.code is BackendErrorCode.VERSION_CONFLICT


def test_unknown_run_reference_reads_outcome_unknown():
    backend = _make_backend()
    with pytest.raises(ExecutionBackendError) as excinfo:
        backend.get_run(BackendRef(kind=RefKind.RUN, issuer_domain="hecate-deepagents", id="missing"))
    assert excinfo.value.error.code is BackendErrorCode.OUTCOME_UNKNOWN


# --- happy path -------------------------------------------------------------------


async def test_scheduled_run_succeeds_with_events_usage_and_cursor_resume():
    backend = _make_backend()
    request = _make_request()
    receipt = backend.submit(request)
    assert receipt.run_ref.issuer_domain == "hecate-deepagents"

    # Idempotent replay with the same content reuses the original receipt.
    assert backend.submit(request) == receipt

    assert await _wait_for_terminal(backend, receipt.run_ref) is RunState.SUCCEEDED

    status = backend.get_run(receipt.run_ref)
    assert status.detail_ns["final_text"] == "订单已发货。"
    assert status.detail_ns["usage"]["total_tokens"] == 13
    assert status.detail_ns["model_calls"] == 1

    # Artifacts: declared empty at this work package (chain lands in M2-T1b).
    assert backend.list_artifacts(receipt.run_ref) == ()

    page = backend.read_events(receipt.run_ref)
    assert page.events, "adapter events must be captured on the run"
    assert all(envelope.payload_schema_ref == "hecate.deepagents.engine_event/0" for envelope in page.events)
    assert page.has_more is False
    first_pass = [envelope.payload for envelope in page.events]

    # A18: resuming from the returned cursor yields no duplicate consumption.
    resumed = backend.read_events(receipt.run_ref, cursor=page.next_cursor)
    assert resumed.events == ()
    assert resumed.has_more is False
    again = backend.read_events(receipt.run_ref, cursor="1")
    assert [envelope.payload for envelope in again.events] == first_pass[1:]


async def test_idempotency_content_conflict_is_refused():
    from dataclasses import replace

    backend = _make_backend()
    request = _make_request(key="idem-da-conflict")
    receipt = backend.submit(request)
    await _wait_for_terminal(backend, receipt.run_ref)

    conflicting = replace(request, input={"messages": [{"role": "user", "content": "不同的内容"}]})
    with pytest.raises(ExecutionBackendError) as error:
        backend.submit(conflicting)
    assert error.value.error.code is BackendErrorCode.VERSION_CONFLICT


async def test_cancel_reports_requested_and_run_observes_cancelled():
    gate = asyncio.Event()

    async def gated_stream(messages, config):
        yield {"content": "开始", "tool_calls": None}
        await gate.wait()
        yield {"content": None, "tool_calls": None, "finish_reason": "stop"}

    backend = _make_backend()
    receipt = backend.submit(_make_request(managed_stream=gated_stream))
    while backend.get_run(receipt.run_ref).state != RunState.RUNNING:
        await asyncio.sleep(0.01)
    cancel_receipt = backend.request_cancel(receipt.run_ref)
    # A request receipt — never reported as APPLIED, even though the run will stop.
    assert cancel_receipt.state is CancelRequestState.REQUESTED
    gate.set()
    assert await _wait_for_terminal(backend, receipt.run_ref) is RunState.CANCELLED
    status = backend.get_run(receipt.run_ref)
    assert status.detail_ns["cancel_state"] == CancelRequestState.APPLIED.value


async def test_cursor_reads_live_events_and_resumes_through_completion():
    gate = asyncio.Event()

    async def gated_stream(messages, config):
        yield {"content": "first"}
        await gate.wait()
        yield {"content": "second", "finish_reason": "stop"}

    backend = _make_backend()
    run_ref = backend.submit(_make_request(managed_stream=gated_stream)).run_ref
    try:
        async with asyncio.timeout(5):
            page = backend.read_events(run_ref)
            while not page.events:
                await asyncio.sleep(0.01)
                page = backend.read_events(run_ref)
        assert backend.get_run(run_ref).state is RunState.RUNNING
        assert [event.payload.get("text") for event in page.events] == ["first"]
    finally:
        gate.set()
    assert await _wait_for_terminal(backend, run_ref) is RunState.SUCCEEDED
    resumed = backend.read_events(run_ref, cursor=page.next_cursor)
    assert [event.payload["type"] for event in resumed.events] == ["text_delta", "run_result"]
    assert resumed.events[0].payload["text"] == "second"


async def test_cancel_before_execution_publishes_terminal_event():
    backend = _make_backend()
    run_ref = backend.submit(_make_request()).run_ref
    assert backend.request_cancel(run_ref).state is CancelRequestState.REQUESTED
    assert await _wait_for_terminal(backend, run_ref) is RunState.CANCELLED
    assert backend.get_run(run_ref).detail_ns["cancel_state"] == CancelRequestState.APPLIED.value
    assert [event.payload["status"] for event in backend.read_events(run_ref).events] == ["cancelled"]


async def test_failed_model_call_reports_failed_state():
    async def broken_stream(messages, config):
        raise RuntimeError("gateway exploded")
        yield  # pragma: no cover

    backend = _make_backend()
    receipt = backend.submit(_make_request(managed_stream=broken_stream))
    assert await _wait_for_terminal(backend, receipt.run_ref) is RunState.FAILED
    assert "gateway exploded" in backend.get_run(receipt.run_ref).detail_ns["reason"]


def test_durable_config_without_lease_is_refused():
    """Persistent deployments must fence checkpoint writes with the lease."""
    from hecate_runtime.ports import StubRuntimePort

    from hecate.core.composition.deepagents import assemble_deepagents_config

    with pytest.raises(ValueError) as excinfo:
        assemble_deepagents_config(
            StubRuntimePort(),
            model_config={"model": "authorized/order-model"},
            checkpoint_store=object(),
            lease=None,
        )
    assert "lease" in str(excinfo.value)


def test_foreign_reference_kind_is_rejected():
    backend = _make_backend()
    with pytest.raises(ExecutionBackendError) as excinfo:
        backend.get_run(BackendRef(kind=RefKind.TASK, issuer_domain="hecate-deepagents", id="x"))
    assert excinfo.value.error.code is BackendErrorCode.UNSUPPORTED


# --- M2-T1b: persistable digest + durable mode ------------------------------------


async def test_idempotent_digest_ignores_runtime_object_identity():
    """The digest covers persistable facts — fresh callback instances replay."""
    from dataclasses import replace as dc_replace

    backend = _make_backend()
    request = _make_request(key="idem-da-facts")
    receipt = backend.submit(request)
    await _wait_for_terminal(backend, receipt.run_ref)

    # A "reassembly in another process": same authorized facts, new callbacks.
    fresh = dc_replace(
        request,
        backend_config_ns={
            "deepagents": {**request.backend_config_ns["deepagents"], "managed_stream": _scripted_stream()}
        },
    )
    assert backend.submit(fresh) == receipt, "identical persistable facts must replay the original receipt"


async def test_persistable_digest_detects_fact_changes():
    from dataclasses import replace as dc_replace

    backend = _make_backend()
    request = _make_request(key="idem-da-drift")
    backend.submit(request)
    drifted_cfg = {
        **request.backend_config_ns["deepagents"],
        "system_prompt": "已变更的指令。",
    }
    drifted = dc_replace(request, backend_config_ns={"deepagents": drifted_cfg})
    with pytest.raises(ExecutionBackendError) as error:
        backend.submit(drifted)
    assert error.value.error.code is BackendErrorCode.VERSION_CONFLICT


def test_durable_mode_preserves_unsupported_backend_interactions():
    capabilities = DeepAgentsExecutionBackend(durable_mode=True).describe_capabilities()
    for capability in ("provide_input", "resolve_approval", "pause", "resume"):
        assert capabilities.level_of(capability) is CapabilityLevel.UNSUPPORTED
        assert capability not in capabilities.verification


async def test_paused_run_maps_to_paused_state_with_wait_detail():
    """B13: a governed pause is an observable paused state, not a failure."""
    from hecate_deepagents.tools import ControlledActionResult

    from hecate.execution.backend import RunState as RunStateEnum

    class PausingGateway:
        async def register_batch(self, proposals):
            return "turn-1"

        async def recover_pending_batch(self):
            return {}

        async def resolve(self, call_id):
            from hecate_deepagents.tools import ActionExecutionRef

            return ActionExecutionRef("turn-1", call_id, f"exec-{call_id}")

        async def execute(self, ref):
            return ControlledActionResult(
                status="paused",
                content="waiting for approval",
                ref=ref,
                wait={"wait_kind": "approval", "execution_id": ref.execution_id},
            )

    backend = _make_backend()
    data = load_sample(SAMPLE_REQUEST)
    data["idempotency_key"] = "idem-da-pause"
    data["input"] = {"messages": [{"role": "user", "content": "发货 A-1"}]}
    data["backend_config_ns"] = {
        "deepagents": {
            "managed_stream": _scripted_stream(
                tool_calls=[
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "noop", "arguments": "{}"},
                    }
                ]
            ),
            "system_prompt": "回答订单问题。",
            "gateway": PausingGateway(),
        }
    }
    from hecate.contracts.execution.request import ExecutionRequest

    request = ExecutionRequest.from_dict(data)
    receipt = backend.submit(request)
    assert await _wait_for_terminal(backend, receipt.run_ref) is RunStateEnum.PAUSED
    status = backend.get_run(receipt.run_ref)
    assert status.detail_ns["wait"]["wait_kind"] == "approval"


async def test_composition_entry_binds_the_runtime_port_stream():
    """The assembly helper exposes the port's structured stream as managed path."""

    class _StubPort:
        def __init__(self) -> None:
            self.seen: list[list[dict]] = []
            self.configs: list[dict] = []

        async def llm_invoke_structured(self, messages, config):  # noqa: ANN001
            self.seen.append([dict(m) for m in messages])
            self.configs.append(dict(config))
            yield {"content": "端口路径", "tool_calls": None}
            yield {"content": None, "tool_calls": None, "finish_reason": "stop"}

    port = _StubPort()
    config = assemble_deepagents_config(
        port, model_config={"model": "authorized/order-model", "max_tokens": 321}, system_prompt="组合根指令"
    )
    assert config["managed_stream"] == port.llm_invoke_structured

    backend = _make_backend()
    data = load_sample(SAMPLE_REQUEST)
    data["input"] = {"messages": [{"role": "user", "content": "经组合根提交"}]}
    data["backend_config_ns"] = {"deepagents": config}

    from hecate.contracts.execution.request import ExecutionRequest

    receipt = backend.submit(ExecutionRequest.from_dict(data))
    assert await _wait_for_terminal(backend, receipt.run_ref) is RunState.SUCCEEDED
    assert port.seen and any("经组合根提交" in str(m.get("content")) for m in port.seen[0])
    assert backend.get_run(receipt.run_ref).detail_ns["final_text"] == "端口路径"
    assert port.configs == [{"model": "authorized/order-model", "max_tokens": 321, "tools": None}]


async def test_offloaded_result_read_uses_run_binding_and_current_source_grant() -> None:
    """The platform reader accepts its own durable reference under a live grant."""
    import json

    from hecate_deepagents.offload import OffloadAccessDeniedError

    from hecate.core.composition.deepagents import build_offload_sink, build_run_offload_read_tool
    from hecate.core.storage.memory import InMemoryObjectStorage

    storage = InMemoryObjectStorage()
    owner = {"workspace_id": "workspace", "task_id": "task", "run_id": "run"}
    sink = build_offload_sink(storage, **owner, threshold_bytes=1, source_scopes=("orders",))
    data = "发货记录" * 500
    reference = json.loads(await sink("query_inventory", {}, data))
    current_scopes: list[str] = []

    async def resolve_scopes() -> list[str]:
        return current_scopes

    reader = build_run_offload_read_tool(storage, **owner, resolve_scopes=resolve_scopes)
    current_scopes.append("orders")
    first = await reader.execute("read_offloaded_result", {"reference": reference}, {})
    second = await reader.execute("read_offloaded_result", {"reference": reference, "offset": first["next_offset"]}, {})
    assert first["content"] + second["content"] == data
    assert second["next_offset"] is None

    foreign_reader = build_run_offload_read_tool(
        storage,
        workspace_id=owner["workspace_id"],
        task_id=owner["task_id"],
        run_id="other-run",
        resolve_scopes=resolve_scopes,
    )
    with pytest.raises(OffloadAccessDeniedError):
        await foreign_reader.execute("read_offloaded_result", {"reference": reference}, {})

    current_scopes.clear()
    with pytest.raises(OffloadAccessDeniedError):
        await reader.execute("read_offloaded_result", {"reference": {"object_ref": reference["object_ref"]}}, {})


@pytest.mark.parametrize(
    ("limit", "repair_tools", "expected_state", "category"),
    [
        (1, False, RunState.FAILED, "iteration_limit"),
        (2, True, RunState.FAILED, "invalid_output"),
        (2, False, RunState.SUCCEEDED, None),
    ],
)
async def test_structured_output_repair_uses_original_run_budget_and_idempotency(
    limit, repair_tools, expected_state, category
):
    """A replayed structured request has one bounded, tool-free final answer repair."""
    from dataclasses import replace

    from hecate_deepagents import ExecutionLimits

    model_calls = []

    async def stream(messages, config):
        model_calls.append(messages)
        if len(model_calls) == 1:
            yield {"content": "not JSON", "tool_calls": None}
        else:
            assert config["tools"] is None
            yield {"content": '{"answer": 5}', "tool_calls": None}
            if repair_tools:
                yield {"content": None, "tool_calls": [{"id": "new-call", "function": {"name": "write"}}]}
        yield {"content": None, "usage": {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}}
        yield {"content": None, "tool_calls": None, "finish_reason": "stop"}

    backend = _make_backend()
    request = _make_request(managed_stream=stream)
    request = replace(
        request,
        input={**request.input, "output_schema": {"type": "object", "required": ["answer"]}},
        backend_config_ns={
            "deepagents": {**request.backend_config_ns["deepagents"], "limits": ExecutionLimits(max_model_calls=limit)}
        },
    )
    receipt = backend.submit(request)
    assert backend.submit(request) == receipt
    assert await _wait_for_terminal(backend, receipt.run_ref) is expected_state
    assert backend.submit(request) == receipt
    status = backend.get_run(receipt.run_ref)
    assert status.detail_ns.get("output_error_category") == category
    assert status.detail_ns["model_calls"] == len(model_calls) == limit
    assert status.detail_ns["usage"]["total_tokens"] == limit * 11
    events = [event.payload for event in backend.read_events(receipt.run_ref).events]
    terminal = [event for event in events if event["type"] == "run_result"]
    assert len(terminal) == 1 and terminal[0]["status"] == expected_state.value
    if expected_state is RunState.SUCCEEDED:
        assert terminal[0]["final_text"] == status.detail_ns["final_text"] == '{"answer": 5}'
    else:
        assert terminal[0]["final_text"] is None
    with pytest.raises(ExecutionBackendError) as drift:
        backend.submit(replace(request, input={**request.input, "output_schema": {"type": "string"}}))
    assert drift.value.error.code is BackendErrorCode.VERSION_CONFLICT


async def test_structured_repair_accepts_awaitable_managed_stream():
    """Both inference and repair use the host's awaitable stream contract."""
    from dataclasses import replace

    calls = []

    async def callback(messages, config):
        calls.append(messages)
        return _scripted_stream(content="not JSON" if len(calls) == 1 else '{"answer": 5}')(messages, config)

    backend = _make_backend()
    request = _make_request(managed_stream=callback)
    request = replace(request, input={**request.input, "output_schema": {"type": "object"}})
    receipt = backend.submit(request)
    assert await _wait_for_terminal(backend, receipt.run_ref) is RunState.SUCCEEDED
    assert backend.get_run(receipt.run_ref).detail_ns["final_text"] == '{"answer": 5}'
    assert len(calls) == 2


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_structured_repair_closes_blocked_model_stream(stop):
    """A repair cannot outlive the original run's timeout or a cancel request."""
    from dataclasses import replace

    from hecate_deepagents import ExecutionLimits

    entered = asyncio.Event()
    closed = asyncio.Event()
    calls = 0

    async def callback(messages, config):
        nonlocal calls
        calls += 1
        if calls == 1:
            yield {"content": "not JSON", "tool_calls": None}
            yield {"content": None, "usage": {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}}
            yield {"content": None, "tool_calls": None, "finish_reason": "stop"}
        else:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

    backend = _make_backend()
    request = _make_request(managed_stream=callback)
    request = replace(
        request,
        input={**request.input, "output_schema": {"type": "object"}},
        backend_config_ns={
            "deepagents": {
                **request.backend_config_ns["deepagents"],
                "limits": ExecutionLimits(timeout_seconds=2 if stop == "timeout" else None),
            }
        },
    )
    receipt = backend.submit(request)
    await asyncio.wait_for(entered.wait(), timeout=10)
    if stop == "cancel":
        cancel = backend.request_cancel(receipt.run_ref)
        assert cancel.detail_ns["signalled"] is True
    expected = RunState.CANCELLED if stop == "cancel" else RunState.FAILED
    assert await _wait_for_terminal(backend, receipt.run_ref, timeout=10) is expected
    assert closed.is_set()
    detail = backend.get_run(receipt.run_ref).detail_ns
    assert detail.get("final_text") is None
    assert detail["usage"]["total_tokens"] == 11
    if stop == "timeout":
        assert detail["output_error_category"] == "execution_timeout"
    assert calls == 2


async def test_unconfirmed_structured_terminal_returns_immediate_reconciliation(monkeypatch):
    """The resumed-run controller must never wait out its dispatch timeout or claim success."""
    from dataclasses import replace

    from hecate.execution.backend import backend_error
    from hecate.execution.harness_migration import HarnessRunController

    backend = _make_backend()
    original_persist = backend._persist_run_record

    def lose_terminal(record, state, *, required=False):
        if state == "succeeded" and required:
            raise backend_error(BackendErrorCode.UNREACHABLE, record.run_ref, "terminal record unavailable")
        return original_persist(record, state, required=required)

    monkeypatch.setattr(backend, "_persist_run_record", lose_terminal)
    request = _make_request(
        managed_stream=_scripted_stream(
            content='{"answer": 5}', usage={"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}
        )
    )
    request = replace(request, input={**request.input, "output_schema": {"type": "object"}})
    controller = HarnessRunController(
        backend=backend,
        request=request,
        config=request.backend_config_ns["deepagents"],
        idempotency_key=request.idempotency_key,
    )
    outcome = await asyncio.wait_for(controller.run(), timeout=10)
    assert outcome["status"] == "awaiting_reconciliation"
    assert outcome["error_category"] == "harness_entry_unresolved"
    assert outcome["content"] == ""
    assert outcome["usage"]["total_tokens"] == 11
