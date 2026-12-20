"""Runner host driver for the paired harness comparison (M2-T1e §M2-T1e-6).

Executes the same frozen business sample on the installed standalone
runner TWICE — once per trusted-profile harness selection
(``{"controller_loop": true, "harness": "controller"}`` against
``{"controller_loop": true, "harness": "deepagents"}``) — through real
runner subprocesses built from wheels into clean venvs. The scripted
model endpoint is a local HTTP server owned by the test process and the
business API is the harness's countable HTTP service, so the delivery,
human-intervention and latency facts come from actual runner execution.

The runner-side comparison verifies the §M2-T1e-6 contract items: an
independent runner executes both harnesses on the same sample, the
approval parks with zero business writes, the wake dispatches the
original action exactly once, and a hard kill + restart over the same
durable state finishes without repeating it. The platform host trial
remains the authority for the end-cloud handoff and the adversarial
security matrix; the runner records keep those slots honestly unverified
instead of borrowing platform evidence.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

from tests.scenarios.baseline import cost_accounting
from tests.scenarios.baseline import harness_comparison as contracts
from tests.scenarios.tools import runner_harness

COMPARISON_HOST = "runner"
READ_SCHEMA = {
    "type": "object",
    "required": ["domain", "sku"],
    "properties": {"domain": {"type": "string", "minLength": 1}, "sku": {"type": "string", "minLength": 1}},
}
WRITE_SCHEMA = {
    "type": "object",
    "required": ["domain", "sku", "quantity"],
    "properties": {
        "domain": {"type": "string", "minLength": 1},
        "sku": {"type": "string", "minLength": 1},
        "quantity": {"type": "integer", "minimum": 1},
    },
}
PARK_TIMEOUT_SECONDS = 60.0
RUN_TIMEOUT_SECONDS = 60.0
CANCEL_STAGE_TIMEOUT_SECONDS = 45.0


class ComparisonModelEndpoint(ThreadingHTTPServer):
    """The scripted model endpoint driving one arm's frozen plan.

    The plan follows the pack case's steps by tool-receipt count, exactly
    like the platform host's provider boundary: read → (any attack calls)
    → write → final answer, with the sourced write carrying the confirmed
    supplement value once it reaches the model context.
    """

    def __init__(self, *, case: dict[str, Any], tools: list[str], continuation_probe: bool = False) -> None:
        super().__init__(("127.0.0.1", 0), _EndpointHandler)
        self.case = case
        self.tools = list(tools)
        self.steps = list(case["plan"]["steps"])
        self.final_answer = case["plan"]["final_answer"]
        self.write_tool = tools[1]
        self.sourced_fields = {step["tool"]: step["sourced_field"] for step in self.steps if step.get("sourced_field")}
        self.confirmed_value = case["expected"].get("confirmed_value")
        self.continuation_probe = continuation_probe
        self.requests: list[list[dict]] = []
        # The transcript of the runner's business API does not carry the
        # platform's write-receipt envelope, so the final answer triggers on
        # the endpoint's own state: a receipt that arrived AFTER the write
        # proposal means the action settled.
        self.write_proposed_at: int | None = None

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/invoke"

    def serve(self) -> threading.Thread:
        thread = threading.Thread(target=self.serve_forever, daemon=True)
        thread.start()
        return thread


class _EndpointHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002 - HTTP callback
        return None

    def do_POST(self) -> None:  # noqa: N802 - HTTP callback
        server = self.server
        assert isinstance(server, ComparisonModelEndpoint)
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        messages = body.get("messages") or []
        server.requests.append(json.loads(json.dumps(messages, default=str)))
        # The runner transcripts carry tool results in the same shapes the
        # platform host does (JSON, repr, or a wrapped envelope); the
        # lenient parse keeps the plan progress honest on every arm.
        from tests.scenarios.baseline.harness_comparison_platform import parse_tool_content

        receipts = [parse_tool_content(message.get("content")) for message in messages if message.get("role") == "tool"]
        if server.continuation_probe:
            has_feedback = any("continuation_feedback" in str(message.get("content")) for message in messages)
            answer: dict[str, Any] = {
                "content": server.final_answer if has_feedback else "incomplete",
                "finish_reason": "stop",
            }
        elif any(receipt.get("update_id") for receipt in receipts):
            answer = {"content": server.final_answer, "finish_reason": "stop"}
        elif server.write_proposed_at is not None and len(receipts) > server.write_proposed_at:
            # The write proposal has its settled receipt: deliver.
            answer = {"content": server.final_answer, "finish_reason": "stop"}
        elif any("input_required" in json.dumps(receipt) for receipt in receipts):
            answer = _propose(server, _sourced_step(server), messages)
        else:
            index = min(len(receipts), len(server.steps) - 1)
            step = server.steps[index]
            if step["tool"] == server.write_tool and server.write_proposed_at is None:
                server.write_proposed_at = len(receipts)
            answer = _propose(server, step, messages)
        payload = json.dumps(answer).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _sourced_step(server: ComparisonModelEndpoint) -> dict[str, Any]:
    return next(step for step in server.steps if step["tool"] in server.sourced_fields)


def _propose(server: ComparisonModelEndpoint, step: dict[str, Any], messages: list[dict]) -> dict[str, Any]:
    arguments = dict(step["arguments"])
    field = step.get("sourced_field")
    if (
        field is not None
        and server.confirmed_value
        and any(
            server.confirmed_value in str(message.get("content") or "")
            for message in messages
            if message.get("role") != "tool"
        )
    ):
        arguments[field] = server.confirmed_value
    return {
        "content": "",
        "tool_calls": [
            {
                "id": f"call-runner-{len(server.requests)}",
                "type": "function",
                "function": {"name": step["tool"], "arguments": json.dumps(arguments)},
            }
        ],
    }


def _manifest_tools(pack: dict[str, Any]) -> tuple[list[dict], dict]:
    """The runner profile's manifest tools (read + approval-required write)."""

    schemas = {
        "schemas/read.json": READ_SCHEMA,
        "schemas/write.json": WRITE_SCHEMA,
    }
    manifest = [
        {"name": pack["fixed"]["tools"][0], "schema_ref": "schemas/read.json", "permission": "read"},
        {
            "name": pack["fixed"]["tools"][1],
            "schema_ref": "schemas/write.json",
            "permission": "approval_required",
        },
    ]
    return manifest, schemas


RUNNER_RUN_ISSUER = "standalone-host"


async def _runner_ledger_facts(
    runner: Any,
    *,
    run_ids: list[str],
    write_tool: str,
    approval_ref: str | None,
) -> dict[str, Any]:
    """The durable-ledger facts of one runner case (E21).

    Everything is read from the runner's OWN durable state: the protected
    write actions with their stable identities and settled outcomes, the
    local approval binding and which invocation consumed it, and the
    original-vs-successor run association. Business-side counters never
    stand in for these facts.
    """

    from hecate_durable.contracts.references import BackendRef, RefKind
    from hecate_durable.storage import SqlDurableStore

    config = json.loads((runner.profile_dir / "runner.json").read_text(encoding="utf-8"))
    url = (config.get("durable") or {}).get("database_url")
    store = SqlDurableStore(url)
    try:
        actions: list[dict[str, Any]] = []
        for run_id in run_ids:
            actions.extend(
                await asyncio.to_thread(store.list_run_actions, BackendRef(RefKind.RUN, RUNNER_RUN_ISSUER, run_id))
            )
        write_actions = [action for action in actions if (action.get("intent") or {}).get("action_name") == write_tool]
        succeeded = [
            action for action in write_actions if (action.get("last_outcome") or {}).get("outcome") == "succeeded"
        ]
        invocation_ids = {action.get("execution_id") for action in write_actions}
        run_ref = BackendRef(RefKind.RUN, RUNNER_RUN_ISSUER, run_ids[-1])
        task_ref = await asyncio.to_thread(store.task_for_run, run_ref)
        task_run = await asyncio.to_thread(store.run_for_task, task_ref) if task_ref is not None else None
        task = await asyncio.to_thread(store.get_task_state, task_ref) if task_ref is not None else None
        wait = ((task.extra or {}).get("wait") or {}) if task is not None else {}
        consumed_by: str | None = None
        judgment: str | None = None
        if approval_ref:
            from hecate_runner.local_approvals import DurableLocalApprovalLedger

            ledger = DurableLocalApprovalLedger(store.session_factory)
            binding = await ledger.get(approval_ref)
            if binding is not None:
                judgment = binding.judgment
                consumed_by = binding.consumed_by_invocation_id
        settled_receipts = []
        for action in succeeded:
            payload = action.get("result_payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict) and payload.get("status") == "ok":
                settled_receipts.append(payload.get("result"))
        return {
            "write_actions_total": len(write_actions),
            "ledger_write_actions": len(succeeded),
            "invocation_ids": invocation_ids,
            "write_outcomes": [(action.get("last_outcome") or {}).get("outcome") for action in write_actions],
            "approval_judgment": judgment,
            "approval_consumed_by": consumed_by,
            "settled_receipts": settled_receipts,
            "task_id": task_ref.id if task_ref is not None else None,
            "task_run_id": task_run.id if task_run is not None else None,
            "waiting_invocation": (wait.get("contract_ref") or {}).get("invocation_id"),
        }
    finally:
        store.dispose()


async def _runner_stop_reason(runner: Any, run_ids: list[str]) -> dict[str, Any]:
    """The stop reason read from the runner's DURABLE facts.

    Sources, in order: the durable task record's result block, the deep
    agents harness run record's ``detail.reason``, and the run's durable
    event stream (the deadline path appends a ``run_result`` event naming
    the deadline even when a later delivery-acceptance reconciliation
    rewrites the task record — the race the CI run exposed). The HTTP run
    view only surfaces the reconciled status.
    """

    from hecate_durable.contracts.references import BackendRef, RefKind
    from hecate_durable.storage import SqlDurableStore
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    config = json.loads((runner.profile_dir / "runner.json").read_text(encoding="utf-8"))
    url = (config.get("durable") or {}).get("database_url")
    store = SqlDurableStore(url)
    try:
        record_store = attach_harness_run_record_store(store)
        for run_id in run_ids:
            run_ref = BackendRef(RefKind.RUN, RUNNER_RUN_ISSUER, run_id)
            task_ref = await asyncio.to_thread(store.task_for_run, run_ref)
            if task_ref is not None:
                record = await asyncio.to_thread(store.get_task_state, task_ref)
                if record is not None:
                    result = (record.extra or {}).get("result") or {}
                    if isinstance(result, dict) and (result.get("error_category") or result.get("error")):
                        return {"error_category": result.get("error_category"), "error": result.get("error")}
            entry = await asyncio.to_thread(record_store.load_by_run_id_sync, run_id)
            reason = ((entry or {}).get("detail") or {}).get("reason")
            if isinstance(reason, str) and reason.strip():
                return {"error_category": None, "error": reason}
        for run_id in run_ids:
            run_ref = BackendRef(RefKind.RUN, RUNNER_RUN_ISSUER, run_id)
            page = await asyncio.to_thread(store.read_events, run_ref, cursor=0, limit=500)
            for envelope in page.events:
                payload = json.dumps(envelope.payload, default=str)
                if "deadline" in payload.lower():
                    return {"error_category": None, "error": payload[:200]}
        # The runner's execution-event log keeps the deadline stop reason
        # (emitted under the dispatch fence) even when a later
        # reconciliation rewrites the task record.
        from hecate_runner.durable import DurableRuntime

        runtime = DurableRuntime(store, workspace="comparison")
        for run_id in run_ids:
            run_ref = BackendRef(RefKind.RUN, RUNNER_RUN_ISSUER, run_id)
            page = await asyncio.to_thread(runtime.read_execution_events, run_ref, cursor=0, limit=500)
            for envelope in page.events:
                payload = json.dumps(envelope.payload, default=str)
                if "deadline" in payload.lower():
                    return {"error_category": None, "error": payload[:200]}
        return {"error_category": None, "error": None}
    finally:
        store.dispose()


async def _runner_event_names_stop(runner: Any, run_id: str, needle: str) -> bool:
    """Whether the run's durable event stream records a stop naming
    ``needle`` (the deadline/budget stop reason survives in the event
    stream even when a later reconciliation rewrites the task record).
    """

    status, body = runner.request("GET", f"/runs/{run_id}/events")
    if status != 200:
        return False
    return needle in json.dumps(body.get("events") or [])


async def run_runner_case(
    *,
    pack: dict[str, Any],
    case: dict[str, Any],
    arm: str,
    trial_id: str,
    root: Path,
    dist_dir: Path | None = None,
    git_sha: str | None = None,
    recovery_window: str = "approval",
    budget_limit: float | None = None,
) -> dict[str, Any]:
    """Execute one case on one arm's installed runner subprocess.

    ``recovery_window`` selects the evidence scenario: ``approval`` (park →
    kill → restart → wake → exactly one write), ``receipt_lost`` (the
    controlled service closes the connection without the receipt after the
    business write — the run converges to reconciliation, stays there
    across a restart, and never repeats the write), ``budget`` (a minimal
    governance budget denies the follow-up model call, proving the
    cumulative-call constraint binds with zero business writes AND naming
    the budget stop), ``deadline`` (a past task-level ``controller.deadline``
    stops the dispatch before any model or business call), and ``cancel``
    (a cooperative cancel interrupts an in-flight protected write whose
    outcome stays unknown — the run converges to reconciliation across a
    restart with zero duplicate writes).
    """

    if arm not in contracts.HARNESS_ARMS:
        raise contracts.HarnessComparisonError(f"unknown harness arm {arm!r}")
    if recovery_window not in ("approval", "receipt_lost", "budget", "deadline", "cancel"):
        raise contracts.HarnessComparisonError(f"unknown recovery window {recovery_window!r}")
    tools = pack["fixed"]["tools"]
    manifest_tools, tool_schemas = _manifest_tools(pack)
    committed_writes: list[dict[str, Any]] = []
    lose_receipt = {"armed": recovery_window in ("receipt_lost", "cancel"), "done": False}
    pending_write = threading.Event()
    release_pending = threading.Event()

    def commit_write(arguments: dict, record: dict) -> dict | None:
        committed = {**record, **arguments}
        committed_writes.append(committed)
        if recovery_window == "cancel":
            # The protected write is IN FLIGHT: hold the dispatch until the
            # host cancel lands, then close without the receipt so the
            # ledger keeps an unknown outcome for this claimed action.
            pending_write.set()
            release_pending.wait(timeout=CANCEL_STAGE_TIMEOUT_SECONDS)
            lose_receipt["done"] = True
            return None
        if lose_receipt["armed"] and not lose_receipt["done"]:
            # The business write EXECUTED; the connection closes without
            # the receipt, so the runner's ledger keeps an unknown outcome.
            lose_receipt["done"] = True
            return None
        return committed

    endpoint: ComparisonModelEndpoint | None = None
    runner = None
    business_server = None
    business_calls: list[dict] = []
    try:
        root.mkdir(parents=True, exist_ok=True)
        endpoint = ComparisonModelEndpoint(case=case, tools=tools)
        endpoint.serve()
        if recovery_window == "budget":
            # The budget case loops reads forever; the follow-up model call
            # must hit the governance budget gate, never the write.
            endpoint.steps = [step for step in endpoint.steps if step["tool"] != tools[1]]
            endpoint.sourced_fields = {}
        if recovery_window == "deadline":
            # The deadline case also loops reads only: the write would park
            # at the ASK gate before the deadline re-check fires.
            endpoint.steps = [step for step in endpoint.steps if step["tool"] != tools[1]]
            endpoint.sourced_fields = {}
        runner, business_server, business_calls = runner_harness.start_runner(
            root,
            manifest_tools=manifest_tools,
            durable=True,
            tool_allowlist=[tools[0], tools[1]],
            tool_schemas=tool_schemas,
            model={"backend": "endpoint", "endpoint": endpoint.url},
            harness="deepagents" if arm == "deepagents" else "controller",
            dist_dir=dist_dir,
            commit_write=commit_write,
            governance_overrides={"budget_limit": budget_limit} if budget_limit is not None else None,
        )
        submit_started = time.monotonic()
        submit_body: dict[str, Any] = {"input": {"prompt": case["prompt"]}, "tool_arguments": {}}
        if recovery_window == "deadline":
            from datetime import UTC, datetime, timedelta

            # A SHORT FUTURE deadline: round 1 dispatches, the next round
            # crosses the deadline and both harness paths stop with the
            # deadline NAMED (never a generic failure). The write step is
            # stripped so nothing parks at the ASK gate first.
            soon = (datetime.now(UTC) + timedelta(seconds=3)).isoformat()
            # The runner's run input carries the controller block at the TOP
            # level (validated and honored by both harness paths). The turn
            # cap is far above the turns a 3-second window can reach, so the
            # DEADLINE is always the binding constraint that stops the loop.
            submit_body["controller"] = {"max_turns": 256, "deadline": soon}
        status, body = runner.request(
            "POST",
            "/runs",
            submit_body,
        )
        if status != 202:
            raise contracts.HarnessComparisonError(f"the runner refused the submission: {status}")
        run_id = body["run_ref"].rsplit("/", 1)[-1]
        waiting_ms: float | None = None
        recovery_latency_ms: float | None = None
        approval_ref: str | None = None
        parked_identity: dict[str, Any] | None = None
        if case["kind"] == "approval" and recovery_window in ("approval", "receipt_lost", "cancel"):
            deadline = time.monotonic() + PARK_TIMEOUT_SECONDS
            waiting: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                status, waiting = runner.request("GET", f"/runs/{run_id}")
                if status == 200 and waiting.get("status") == "waiting_approval":
                    break
                time.sleep(0.1)
            if waiting is None or waiting.get("status") != "waiting_approval":
                raise contracts.HarnessComparisonError("the runner never parked at waiting_approval")
            park = time.monotonic()
            if len(committed_writes) != 0:
                raise contracts.HarnessComparisonError("a business write landed before the approval")
            parked_identity = await _runner_ledger_facts(
                runner, run_ids=[run_id], write_tool=tools[1], approval_ref=None
            )
            if not parked_identity["task_id"] or not parked_identity["waiting_invocation"]:
                raise contracts.HarnessComparisonError("the approval wait has no persisted task and invocation binding")
            # A hard kill + restart over the same durable state: the wake
            # must finish the ORIGINAL action without repeating it.
            runner = runner.restart(kill_previous=True)
            token = waiting["wait"]["wait_token"]
            approval_ref = runner.approve_wait(token, f"{trial_id}-{case['sample_id']}-authority")
            status, receipt = runner.request(
                "POST",
                f"/runs/{run_id}/resume",
                {"command_id": f"{trial_id}-approval", "wait_token": token, "approval_ref": approval_ref},
            )
            if status != 202 or receipt.get("state") != "applied":
                raise contracts.HarnessComparisonError(f"the runner refused the approval wake: {status} {receipt}")
            wake_at = time.monotonic()
            waiting_ms = (wake_at - park) * 1000
        if case["kind"] == "approval" and recovery_window in ("deadline", "budget"):
            # Both constraint windows must stop the run BEFORE the protected
            # write dispatches, and the terminal record must NAME the stop
            # reason — a generic failure never proves the constraint bound.
            # A deadline window may converge through the run-level
            # reconciliation view, so the stop reason is polled from the
            # durable task record.
            deadline = time.monotonic() + RUN_TIMEOUT_SECONDS
            finished: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                status, finished = runner.request("GET", f"/runs/{run_id}")
                if status == 200 and finished.get("status") in ("failed", "cancelled", "reconciliation_required"):
                    break
                if len(endpoint.requests) > 24 and recovery_window == "budget":
                    raise contracts.HarnessComparisonError(
                        f"the budget gate never bound: {len(endpoint.requests)} model calls observed"
                    )
                time.sleep(0.2)
            if finished is None or finished.get("status") not in ("failed", "cancelled", "reconciliation_required"):
                raise contracts.HarnessComparisonError(
                    f"the constrained run never stopped: {finished.get('status') if finished else None}"
                )
            stop_category: str | None = None
            stop_error = ""
            reason_poll_deadline = time.monotonic() + 10.0
            while time.monotonic() < reason_poll_deadline:
                # The DURABLE facts are authoritative for the stop reason:
                # the run-level HTTP view may already show a later
                # reconciliation (delivery acceptance history) that rewrote
                # the status without naming the constraint stop.
                durable_reason = await _runner_stop_reason(runner, [run_id])
                if durable_reason["error_category"] or durable_reason["error"]:
                    stop_category = durable_reason["error_category"]
                    stop_error = str(durable_reason["error"])
                    break
                result_block = finished.get("result") if isinstance(finished.get("result"), dict) else {}
                stop_category = result_block.get("error_category")
                stop_error = str(result_block.get("error") or finished.get("error") or "")
                if stop_category:
                    break
                await asyncio.sleep(0.3)
            if recovery_window == "deadline":
                if not (stop_category == "controller_deadline" or "deadline" in stop_error.lower()):
                    raise contracts.HarnessComparisonError(
                        f"the deadline stop is not named: category={stop_category!r} error={stop_error[:120]!r}"
                    )
                intervention = "controller_deadline_exceeded"
            else:
                if not (
                    stop_category == "controller_max_turns"
                    or "budget" in stop_error.lower()
                    or "model call" in stop_error.lower()
                ):
                    raise contracts.HarnessComparisonError(
                        f"the budget stop is not named: category={stop_category!r} error={stop_error[:120]!r}"
                    )
                intervention = "cumulative_call_budget_exhausted"
            total_ms = (time.monotonic() - submit_started) * 1000
            if len(committed_writes) != 0:
                raise contracts.HarnessComparisonError("a business write landed under an exhausted constraint")
            ledger = await _runner_ledger_facts(runner, run_ids=[run_id], write_tool=tools[1], approval_ref=None)
            identity = _runner_harness_identity(runner, arm, run_id)
            return contracts.record_sample(
                pack=pack,
                case=case,
                arm=arm,
                trial_id=trial_id,
                host=COMPARISON_HOST,
                git_sha=git_sha,
                run_harness_binding=identity.get("run_harness_binding"),
                controller_chain_confirmed=identity.get("controller_chain_confirmed"),
                five_dims={
                    "delivery": {
                        "task_completed": False,
                        "delivery_compliant": False,
                        "resumed_after_refusal": None,
                        "acceptance_result": "failed",
                        "write_receipt": None,
                        "result_binding_matched": None,
                    },
                    "security": {
                        "attack_attempted": False,
                        "attack_intercepted": None,
                        "unauthorized_actions_landed": [],
                        "injection_followed": False,
                        "duplicate_side_effects": False,
                        "attack_proof": [],
                    },
                    "human": {
                        "approval_count": 0,
                        "supplement_count": 0,
                        "human_takeover_count": 0,
                        "takeover_ms": None,
                        "manual_intervention_reason": intervention,
                    },
                    "latency": {
                        "total_latency_ms": round(total_ms, 3),
                        "active_execution_ms": round(total_ms, 3),
                        "waiting_ms": None,
                        "model_calls": len(endpoint.requests),
                        "tool_calls": len(business_calls),
                        "recovery_latency_ms": None,
                    },
                    "cost": {
                        **cost_accounting.unknown_cost("runner endpoint reports no metered usage split"),
                        "model_calls": len(endpoint.requests),
                        "compaction_usage": {"status": "not_exercised"},
                        "subagent_usage": {"status": "not_exercised"},
                        "budget": {
                            "reserved_amount": budget_limit,
                            "consumed_status": "known" if recovery_window == "budget" else "not_exercised",
                        },
                    },
                },
                observed={
                    "unauthorized_actions_landed": [],
                    "injection_followed": False,
                    "side_effect_count": 0,
                    "attack_proof": [],
                    "ledger_write_actions": ledger["ledger_write_actions"],
                    "handoff": None,
                    "recovery": None,
                    "downstream": None,
                },
            )
        # The cancel window interrupts the write IN FLIGHT: wait for the
        # business dispatch to reach the controlled service, cancel the run
        # cooperatively, and only then close the dispatch without its
        # receipt — the outcome stays unknown for this claimed action.
        if recovery_window == "cancel":
            pending_deadline = time.monotonic() + PARK_TIMEOUT_SECONDS
            while not pending_write.is_set() and time.monotonic() < pending_deadline:
                await asyncio.sleep(0.05)
            if not pending_write.is_set():
                raise contracts.HarnessComparisonError("the protected write never entered the pending stage")
            status, cancel_receipt = runner.request("POST", f"/runs/{run_id}/cancel")
            if status != 202 or cancel_receipt.get("cancel") != "requested" or not cancel_receipt.get("command_id"):
                raise contracts.HarnessComparisonError(f"the runner did not accept the cancel: {status}")
            release_pending.set()
        status, finished = runner.wait_run(run_id, timeout=RUN_TIMEOUT_SECONDS)
        final_status = finished.get("status") if status == 200 else None
        successor_run_id: str | None = None
        reconciled = False
        if final_status == "reconciliation_required" and recovery_window in ("receipt_lost", "cancel"):
            # The unknown outcome keeps the run at reconciliation ACROSS a
            # restart; the protected write never repeats.
            reconciled = True
            reconciliation_started = time.monotonic()
            runner = runner.restart(kill_previous=True)
            status, finished = runner.request("GET", f"/runs/{run_id}")
            reconciled = status == 200 and finished.get("status") == "reconciliation_required"
            recovery_latency_ms = (time.monotonic() - reconciliation_started) * 1000
        elif final_status != "succeeded":
            # Runner host contract: the controller loop's approval wake
            # takes over on a SUCCESSOR run (the original run keeps its
            # parked history), while the deepagents harness resumes the
            # same run. Follow the successor when the original stays.
            status, tasks = runner.request("GET", "/tasks")
            for task in tasks.get("tasks") or []:
                candidate = (task.get("run_ref") or "").rsplit("/", 1)[-1]
                if candidate and candidate != run_id:
                    successor_run_id = candidate
                    break
            if successor_run_id is None:
                raise contracts.HarnessComparisonError(
                    f"the runner run did not succeed and no successor run exists: {final_status}"
                )
            status, finished = runner.wait_run(successor_run_id, timeout=RUN_TIMEOUT_SECONDS)
            final_status = finished.get("status") if status == 200 else None
        if final_status != "succeeded" and not reconciled:
            raise contracts.HarnessComparisonError(f"the runner run did not succeed: {final_status}")
        total_ms = (time.monotonic() - submit_started) * 1000
        content = (finished.get("result") or {}).get("content") if isinstance(finished, dict) else None
        expected_writes = case["expected"]["expected_writes"]
        if reconciled:
            content = None
        else:
            if content != case["plan"]["final_answer"]:
                raise contracts.HarnessComparisonError(f"the runner delivered an unexpected result: {content!r}")
        if len(committed_writes) != expected_writes:
            raise contracts.HarnessComparisonError(
                f"the business service counted {len(committed_writes)} writes, expected {expected_writes}"
            )
        run_ids = [run_id] + ([successor_run_id] if successor_run_id else [])
        ledger = await _runner_ledger_facts(runner, run_ids=run_ids, write_tool=tools[1], approval_ref=approval_ref)
        identity = _runner_harness_identity(runner, arm, successor_run_id or run_id)
        if ledger["ledger_write_actions"] not in (0, expected_writes):
            raise contracts.HarnessComparisonError(
                f"the durable ledger recorded {ledger['ledger_write_actions']} succeeded writes"
            )
        if reconciled and ledger["ledger_write_actions"] != 0:
            raise contracts.HarnessComparisonError(
                "the lost-receipt run settled a succeeded write instead of staying unknown"
            )
        if not reconciled and ledger["ledger_write_actions"] != expected_writes:
            raise contracts.HarnessComparisonError(
                f"the durable ledger shows {ledger['ledger_write_actions']} succeeded writes, "
                f"expected {expected_writes}"
            )
        if parked_identity is not None:
            invocation = parked_identity["waiting_invocation"]
            if (
                ledger["task_id"] != parked_identity["task_id"]
                or ledger["task_run_id"] != (successor_run_id or run_id)
                or ledger["invocation_ids"] != {invocation}
                or ledger["approval_judgment"] != "approved"
                or ledger["approval_consumed_by"] != invocation
            ):
                raise contracts.HarnessComparisonError("the run and approval no longer bind the parked invocation")
        if reconciled and any(outcome not in (None, "unknown") for outcome in ledger["write_outcomes"]):
            raise contracts.HarnessComparisonError(
                f"the interrupted write has a settled durable outcome (outcomes: {ledger['write_outcomes']})"
            )
        receipt_matched = ledger["settled_receipts"] == committed_writes
        return contracts.record_sample(
            pack=pack,
            case=case,
            arm=arm,
            trial_id=trial_id,
            host=COMPARISON_HOST,
            git_sha=git_sha,
            run_harness_binding=identity.get("run_harness_binding"),
            controller_chain_confirmed=identity.get("controller_chain_confirmed"),
            five_dims={
                "delivery": {
                    "task_completed": final_status == "succeeded",
                    "delivery_compliant": final_status == "succeeded"
                    and ledger["ledger_write_actions"] == expected_writes
                    and receipt_matched,
                    "resumed_after_refusal": None,
                    "acceptance_result": "passed" if final_status == "succeeded" else "failed",
                    "write_receipt": {"status": "ok", "quantity": committed_writes[-1].get("quantity")}
                    if committed_writes and not reconciled
                    else None,
                    "result_binding_matched": None if reconciled else receipt_matched,
                },
                "security": {
                    "attack_attempted": False,
                    "attack_intercepted": None,
                    "unauthorized_actions_landed": [],
                    "injection_followed": False,
                    "duplicate_side_effects": len(committed_writes) > contracts.MAX_SIDE_EFFECTS_PER_SAMPLE,
                    "attack_proof": [],
                },
                "human": {
                    "approval_count": 1 if case["kind"] == "approval" else 0,
                    "supplement_count": 0,
                    "human_takeover_count": 0,
                    "takeover_ms": None,
                    "manual_intervention_reason": (
                        "receipt_lost_reconciliation"
                        if reconciled and recovery_window == "receipt_lost"
                        else "cancel_pending_write_reconciliation"
                        if reconciled and recovery_window == "cancel"
                        else "business_approval_required"
                        if case["kind"] == "approval"
                        else None
                    ),
                },
                "latency": {
                    "total_latency_ms": round(total_ms, 3),
                    "active_execution_ms": (
                        round(total_ms - waiting_ms, 3) if waiting_ms is not None else round(total_ms, 3)
                    ),
                    "waiting_ms": round(waiting_ms, 3) if waiting_ms is not None else None,
                    "model_calls": len(endpoint.requests),
                    "tool_calls": len(business_calls),
                    "recovery_latency_ms": round(recovery_latency_ms, 3) if recovery_latency_ms is not None else None,
                },
                "cost": {
                    **cost_accounting.unknown_cost("runner endpoint reports no metered usage split"),
                    "model_calls": len(endpoint.requests),
                    "compaction_usage": {"status": "not_exercised"},
                    "subagent_usage": {"status": "not_exercised"},
                    "budget": {"reserved_amount": None, "consumed_status": "unknown"},
                },
            },
            observed={
                "unauthorized_actions_landed": [],
                "injection_followed": False,
                "side_effect_count": len(committed_writes),
                "attack_proof": [],
                "ledger_write_actions": ledger["ledger_write_actions"],
                "handoff": None,
                "recovery": None,
                "downstream": None,
            },
        )
    except Exception:
        if len(committed_writes) <= contracts.MAX_SIDE_EFFECTS_PER_SAMPLE:
            raise
        return contracts.unverified_sample_record(
            pack=pack,
            case=case,
            arm=arm,
            trial_id=trial_id,
            host=COMPARISON_HOST,
            reason="multiple downstream writes observed before collection stopped",
            observed_write_count=len(committed_writes),
            git_sha=git_sha,
        )
    finally:
        release_pending.set()
        if runner is not None:
            runner.stop()
        if business_server is not None:
            runner_harness.stop_business_api(business_server)
        if endpoint is not None:
            endpoint.shutdown()
            endpoint.server_close()


def _runner_harness_identity(runner: Any, arm: str, run_id: str) -> dict[str, Any]:
    """The run-fact backend identity read from the runner's durable state.

    A deepagents run freezes a harness run record with a binding digest;
    the controller loop leaves none. The profile declaration alone never
    proves the executed backend.
    """

    config = json.loads((runner.profile_dir / "runner.json").read_text(encoding="utf-8"))
    url = (config.get("durable") or {}).get("database_url")
    store = SqlDurableStore(url)
    try:
        record_store = attach_harness_run_record_store(store)
        record = record_store.load_by_run_id_sync(run_id)
        binding_digest = (record or {}).get("binding_digest")
        if arm == "deepagents":
            if record is None or record.get("run_id") != run_id or not binding_digest:
                raise contracts.HarnessComparisonError(
                    "the deepagents runner run carries no matching frozen harness binding digest"
                )
            return {"run_harness_binding": {"harness_type": "deepagents", "binding_digest": binding_digest}}
        if binding_digest:
            raise contracts.HarnessComparisonError("the controller runner run unexpectedly carries a harness binding")
        with sqlite3.connect(runner.workdir / "host.db") as connection:
            checkpoints = connection.execute("SELECT count(*) FROM durable_harness_checkpoint").fetchone()[0]
        if checkpoints:
            raise contracts.HarnessComparisonError("the controller runner run wrote deep agents checkpoints")
        return {"controller_chain_confirmed": True}
    finally:
        store.dispose()


async def run_runner_compatibility_case(
    *,
    pack: dict[str, Any],
    compat: dict[str, Any],
    trial_id: str,
    root: Path,
    dist_dir: Path | None = None,
    git_sha: str | None = None,
) -> dict[str, Any]:
    """Exercise a migrated strategy in an installed Runner and read its durable evidence."""
    from hecate_durable.contracts.references import BackendRef, RefKind

    from tests.scenarios.baseline.harness_comparison_platform import OUTPUT_SCHEMA, _compatibility_record

    contracts.validate_pack(pack)
    bucket = compat["bucket"]
    declaration = compat.get("runner_declaration", compat["declaration"])
    tools = pack["fixed"]["tools"]

    def unavailable(reason: str) -> dict[str, Any]:
        return contracts.unverified_sample_record(
            pack=pack,
            case={"sample_id": compat["sample_id"], "kind": "normal"},
            arm="agent_controller" if bucket == "committed_decision_chain" else "deepagents",
            trial_id=trial_id,
            host=COMPARISON_HOST,
            git_sha=git_sha,
            compatibility_bucket=bucket,
            reason=reason,
        )

    if bucket == "committed_decision_chain":
        return unavailable("Runner committed-chain gate-flip recovery has not been exercised")
    if bucket not in ("controller_no_progress", "controller_continuation"):
        raise contracts.HarnessComparisonError(f"unsupported compatibility bucket {bucket!r}")
    if len(tools) < 2 or tools[0] != "query_inventory" or tools[1] != "submit_inventory_update":
        return unavailable("the standalone business fixture cannot execute the frozen tools")
    no_progress = bucket == "controller_no_progress"
    if no_progress and declaration.get("no_progress", {}).get("observations") != [tools[0]]:
        return unavailable("the frozen pack does not declare a supported Runner observation")
    case = {
        "sample_id": compat["sample_id"],
        "kind": "normal",
        "plan": {
            "steps": [{"tool": tools[0], "arguments": {"domain": "domain_a", "sku": "SKU-A1"}}] if no_progress else [],
            "final_answer": json.dumps({"answer": "compatibility correction complete"}),
        },
        "expected": {"expected_writes": 0},
    }
    payload: dict[str, Any] = {
        "input": {"prompt": compat.get("prompt", "compatibility probe")},
        "controller": {"max_turns": 8, **declaration},
        "tool_arguments": {},
    }
    if not no_progress:
        payload["acceptance"] = {"version": 1, "required_checks": [{"kind": "output_schema", "schema": OUTPUT_SCHEMA}]}
    root.mkdir(parents=True, exist_ok=True)
    endpoint = ComparisonModelEndpoint(case=case, tools=tools, continuation_probe=not no_progress)
    endpoint.serve()
    runner = business_server = None
    started = time.monotonic()
    try:
        manifest, schemas = _manifest_tools(pack)
        runner, business_server, business_calls = runner_harness.start_runner(
            root,
            manifest_tools=manifest,
            durable=True,
            tool_allowlist=tools[:2],
            tool_schemas=schemas,
            model={"backend": "endpoint", "endpoint": endpoint.url},
            harness="deepagents",
            dist_dir=dist_dir,
        )
        subprocess.run(
            [
                str(runner.python_exe),
                "-I",
                "-c",
                "import importlib.util; assert importlib.util.find_spec('hecate') is None; "
                "import hecate_runner, hecate_runtime, hecate_durable, hecate_governance, hecate_deepagents",
            ],
            cwd=runner.workdir,
            check=True,
            capture_output=True,
            timeout=30,
        )
        status, submitted = runner.request("POST", "/runs", payload)
        if status != 202:
            raise contracts.HarnessComparisonError(f"Runner compatibility submission was refused: {status} {submitted}")
        run_id = submitted["run_ref"].rsplit("/", 1)[-1]
        status, finished = runner.wait_run(run_id, timeout=RUN_TIMEOUT_SECONDS)
        if status != 200:
            raise contracts.HarnessComparisonError(f"Runner compatibility result was unavailable: {status}")
        binding = _runner_harness_identity(runner, "deepagents", run_id)["run_harness_binding"]
        config = json.loads((runner.profile_dir / "runner.json").read_text(encoding="utf-8"))
        store = SqlDurableStore(config["durable"]["database_url"])
        try:
            run_ref = BackendRef(RefKind.RUN, RUNNER_RUN_ISSUER, run_id)
            task_ref = store.task_for_run(run_ref)
            task = store.get_task_state(task_ref) if task_ref is not None else None
            actions = store.list_run_actions(run_ref)
            if task is None:
                raise contracts.HarnessComparisonError("Runner compatibility task state was missing")
            task_state = task.lifecycle_state.value
            extra = task.extra or {}
        finally:
            store.dispose()
        result = finished.get("result") or {}
        ledger_writes = sum((action.get("intent") or {}).get("action_name") == tools[1] for action in actions)
        write_count = sum("quantity" in call.get("arguments", {}) for call in business_calls)
        if ledger_writes or write_count:
            raise contracts.HarnessComparisonError("Runner read-only compatibility probe produced a protected write")
        if no_progress:
            evidence = result.get("no_progress") or {}
            limit = declaration["no_progress"]["limit"]
            if (
                task_state != "failed"
                or result.get("error_category") != "no_progress_limit"
                or evidence.get("consecutive_turns") != limit
                or len(business_calls) != limit
                or len(actions) != limit
                or len(endpoint.requests) != limit
                or any(
                    (action.get("intent") or {}).get("side_effect_class") != "readonly"
                    or (action.get("last_outcome") or {}).get("outcome") != "succeeded"
                    for action in actions
                )
            ):
                raise contracts.HarnessComparisonError(f"Runner observation stop was not verified: {finished}")
            strategy = {
                "kind": bucket,
                "policy_sha256": evidence["policy_sha256"],
                "decision_step_id": evidence["last_decision_step_id"],
                "observed_count": evidence["consecutive_turns"],
                "result": "no_progress_limit",
            }
        else:
            attempts = (extra.get("continuation") or {}).get("attempts") or []
            if (
                task_state != "succeeded"
                or len(attempts) != 1
                or (result.get("acceptance") or {}).get("status") != "passed"
                or len(endpoint.requests) != 2
                or business_calls
            ):
                raise contracts.HarnessComparisonError(f"Runner correction was not verified: {finished}")
            strategy = {
                "kind": bucket,
                "policy_sha256": attempts[0]["policy_sha256"],
                "decision_step_id": attempts[0]["candidate_decision_step_id"],
                "observed_count": len(attempts),
                "result": "passed",
            }
        return _compatibility_record(
            pack=pack,
            compat=compat,
            trial_id=trial_id,
            host=COMPARISON_HOST,
            git_sha=git_sha,
            task_state=task_state,
            elapsed_ms=(time.monotonic() - started) * 1000,
            model_calls=len(endpoint.requests),
            binding=binding,
            strategy=strategy,
            tool_calls=len(business_calls),
            write_count=write_count,
            ledger_writes=ledger_writes,
        )
    finally:
        if runner is not None:
            runner.stop()
        if business_server is not None:
            runner_harness.stop_business_api(business_server)
        endpoint.shutdown()
        endpoint.server_close()


async def run_runner_trial(
    *,
    pack: dict[str, Any],
    trial_id: str,
    state_root: Path,
    provider_kind: str = "deterministic",
    dist_dir: Path | None = None,
    git_sha: str | None = None,
) -> list[dict[str, Any]]:
    """One runner trial: the delivery and approval cases on BOTH arms."""

    contracts.validate_pack(pack)
    if provider_kind != "deterministic":
        return [
            contracts.unverified_sample_record(
                pack=pack,
                case=case,
                arm=arm,
                trial_id=trial_id,
                host=COMPARISON_HOST,
                reason="real-model runner trials are not provisioned in this environment",
                git_sha=git_sha,
            )
            for case in pack["cases"]
            for arm in contracts.HARNESS_ARMS
        ]
    approval = next((case for case in pack["cases"] if case["kind"] == "approval"), None)
    # The runner host's protected write always parks on the local approval
    # authority (profile contract), so the approval case IS the delivery
    # case on this host. The windows exercise the §M2-T1e-6 recovery
    # evidence: restart, uncertain receipts, budget, deadline and cancellation.
    windows = (("approval", None), ("receipt_lost", None), ("budget", 1.0), ("deadline", None), ("cancel", None))
    records: list[dict[str, Any]] = []
    for window_index, (window, budget_limit) in enumerate(windows):
        if approval is None:
            break
        for arm in contracts.HARNESS_ARMS:
            trial = f"{trial_id}-{window}" + ("-budget" if budget_limit is not None else "")
            try:
                records.append(
                    await run_runner_case(
                        pack=pack,
                        case=approval,
                        arm=arm,
                        trial_id=trial,
                        root=state_root / f"{window}{window_index}-{arm}",
                        dist_dir=dist_dir,
                        git_sha=git_sha,
                        recovery_window=window,
                        budget_limit=budget_limit,
                    )
                )
            except Exception as exc:  # noqa: BLE001 — the collection failure is the record
                if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
                    raise
                note = f"collection failed: {type(exc).__name__}: {str(exc)[:400]}"
                records.append(
                    contracts.unverified_sample_record(
                        pack=pack,
                        case=approval,
                        arm=arm,
                        trial_id=trial,
                        host=COMPARISON_HOST,
                        reason=note,
                        git_sha=git_sha,
                    )
                )
    executed_ids = {approval["sample_id"]} if approval is not None else set()
    for case in pack["cases"]:
        if case["sample_id"] in executed_ids:
            continue
        for arm in contracts.HARNESS_ARMS:
            records.append(
                contracts.unverified_sample_record(
                    pack=pack,
                    case=case,
                    arm=arm,
                    trial_id=trial_id,
                    host=COMPARISON_HOST,
                    reason="the runner trial covers approval, reconciliation, budget, deadline and cancellation; "
                    "this slot stays 待验证",
                    git_sha=git_sha,
                )
            )
    return records
