"""SC08: the Deep Agents harness over the real managed chain.

A managed delivery parks the Deep Agents run at a durable approval wait;
the platform issues TWO resume commands through the real task-control
service; each wake creates a successor run (the managed path rebinds the
run linkage) whose governed gateway adopts the previous run's pending
action under its ORIGINAL stable identity. The business side counts
exactly one dispatch per logical action, the second command's effect
receipt is lost once (503) and still applies exactly once, and the
platform projection succeeds only after both successor associations land.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from tests.scenarios.tools import runner_harness
from tests.scenarios.tools.managed_platform import (
    ADMIN,
    ISSUER,
    ROOT_NAME,
    SECRET,
    WS,
    build_managed_stack,
    serve_over_tcp,
)

pytestmark = [
    pytest.mark.skipif(
        not runner_harness.uv_available(),
        reason="uv is required for the clean-install harness",
    ),
]

WRITE_SCHEMA = {
    "type": "object",
    "required": ["domain", "sku", "quantity"],
    "properties": {
        "domain": {"type": "string", "minLength": 1},
        "sku": {"type": "string", "minLength": 1},
        "quantity": {"type": "integer", "minimum": 1},
    },
}
TOOL_SCHEMAS = {"schemas/write.json": WRITE_SCHEMA}
MANIFEST_TOOLS = [
    {"name": "submit_inventory_update", "schema_ref": "schemas/write.json", "permission": "approval_required"}
]
ARGS_1 = {"domain": "domain_a", "sku": "SKU-A1", "quantity": 3}
ARGS_2 = {"domain": "domain_a", "sku": "SKU-A1", "quantity": 5}
FINAL_TEXT = "SC08 chain complete"


class _ScriptedHandler(BaseHTTPRequestHandler):
    """Script new proposals and their re-proposals in fresh successor threads."""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        messages = body.get("messages") or []
        tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        self.server.confirmed_at_request.append(frozenset(self.server.faults.confirmed_runs))
        self.server.messages.append(messages)
        turn = len(self.server.messages) - 1
        expected_calls = (ARGS_1, ARGS_1, ARGS_2, ARGS_2)
        call_args = expected_calls[turn] if turn < len(expected_calls) else None
        if bool(tool_messages) != (turn in (2, 4)):
            self.send_error(422, "unexpected tool receipt history")
            return
        if call_args is not None:
            answer: dict = {
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call-{turn + 1}",
                        "type": "function",
                        "function": {"name": "submit_inventory_update", "arguments": json.dumps(call_args)},
                    }
                ],
            }
        else:
            if not self.server.release_final.wait(timeout=20):
                self.send_error(504, "test did not release the final model response")
                return
            answer = {"content": FINAL_TEXT, "finish_reason": "stop"}
        payload = json.dumps(answer).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args) -> None:  # noqa: ARG002
        return None


@pytest.fixture(scope="module")
def wheel_dist(tmp_path_factory) -> Path:
    dist = Path(tmp_path_factory.mktemp("sc08-wheels"))
    runner_harness.ensure_wheels(dist)
    return dist


@pytest.fixture
def auth_context():
    from hecate.core.auth_context import AuthContext
    from hecate.models.workspace_member import WorkspaceRole

    return AuthContext(
        user_id=ADMIN, org_id=WS, workspace_id=WS, role=WorkspaceRole.ADMIN, auth_method="jwt", api_key_scope=None
    )


@pytest.fixture
async def sc08_stack(auth_context, managed_secrets, tmp_path):
    async with build_managed_stack(auth_context, tmp_path) as stack:
        yield stack


def _control_plane(base_url: str) -> dict:
    return {
        "base_url": base_url,
        "workspace_id": str(WS),
        "trust_root": ROOT_NAME,
        "host_id": "installed-runner-sc08",
        "issuer_domain": ISSUER,
        "secret_ref": "file:secrets/managed-secret",
        "poll_interval_seconds": 0.05,
        "data_domains": ["domain_a"],
    }


def _write_calls(calls: list[dict]) -> list[dict]:
    return [c for c in calls if (c.get("arguments") or {}).get("quantity") is not None]


async def _wait_local_waiting(stack, runner, delivery_id: str, timeout: float = 60.0) -> dict:
    from hecate_durable.contracts.durable import TaskLifecycleState
    from hecate_durable.contracts.references import BackendRef, RefKind
    from hecate_durable.storage import SqlDurableStore

    config = json.loads((runner.profile_dir / "runner.json").read_text(encoding="utf-8"))
    url = (config.get("durable") or {}).get("database_url")
    deadline = asyncio.get_running_loop().time() + timeout
    last = None
    while asyncio.get_running_loop().time() < deadline:
        store = SqlDurableStore(url)
        try:
            record = store.get_task_state(BackendRef(RefKind.TASK, "managed-host", f"managed-{delivery_id}"))
            run_ref = store.run_for_task(record.task_ref) if record is not None else None
        finally:
            store.dispose()
        if record is not None:
            last = {
                "lifecycle": record.lifecycle_state.value,
                "wait": record.extra.get("wait"),
                "run": run_ref.id if run_ref is not None else None,
            }
            if record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL:
                return last
        await asyncio.sleep(0.1)
    raise AssertionError(f"delivery {delivery_id} never parked at waiting_approval; last={last}")


async def _issue_wake(stack, task_id: uuid.UUID, *, command_id: str, wait_token: str, approval_ref: str) -> Any:
    from hecate.contracts.execution.durable import ControlCommandKind

    return await _issue_platform_command(
        stack,
        task_id,
        ControlCommandKind.RESUME,
        command_id=command_id,
        detail_ns={"wait_token": wait_token, "approval_ref": approval_ref},
    )


async def _issue_live_input(stack, task_id: uuid.UUID) -> Any:
    from hecate.contracts.execution.durable import ControlCommandKind
    from hecate.execution.task_input import TASK_LIVE_INPUT_SCHEMA_REF

    return await _issue_platform_command(
        stack,
        task_id,
        ControlCommandKind.PROVIDE_INPUT,
        command_id="sc08-live-input",
        expected_revision=0,
        payload={"schema_version": 1, "content": {"text": "sc08-live-supplement"}},
        payload_schema_ref=TASK_LIVE_INPUT_SCHEMA_REF,
    )


async def _issue_platform_command(stack, task_id: uuid.UUID, kind, **kwargs) -> Any:
    from hecate.execution.task_control import TaskControlService

    platform_store = stack["platform_store"]
    async with stack["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=platform_store,
            recorder=platform_store,
            backend="postgres",
            ledger_source="core",
            session_factory=stack["session_factory"],
        )
        result = await service.issue_command(
            workspace_id=WS,
            task_id=task_id,
            kind=kind,
            issuer="sc08-platform",
            **kwargs,
        )
        await db.commit()
        return result


async def _wait_command_state(stack, command_id: str, expected: set[str], timeout: float = 45.0) -> Any:
    from hecate.contracts.execution.durable import CommandState

    wanted = {CommandState(state) for state in expected}
    platform_store = stack["platform_store"]
    deadline = asyncio.get_running_loop().time() + timeout
    record = None
    while asyncio.get_running_loop().time() < deadline:
        record = await asyncio.to_thread(platform_store.get, command_id)
        if record is not None and record.state in wanted:
            return record
        await asyncio.sleep(0.05)
    raise AssertionError(f"command {command_id} did not reach {expected}; record={record}")


async def _wait_projected_succeeded(stack, delivery_id: str, runner, calls) -> dict:
    from hecate.models.managed_delivery import ManagedDeliveryModel
    from hecate.models.run import RunModel

    deadline = asyncio.get_running_loop().time() + 120
    observed = None
    while asyncio.get_running_loop().time() < deadline:
        async with stack["session_factory"]() as db:
            delivery = await db.get(ManagedDeliveryModel, uuid.UUID(delivery_id))
            if delivery is not None:
                run = await db.get(RunModel, uuid.UUID(delivery.run_ref["id"]))
                projection = dict(run.projection or {}) if run is not None else {}
                successors = []
                for attempt in (delivery.accepted_refs or {}).get("successor_runs") or []:
                    platform_ref = attempt.get("platform_run_ref") or {}
                    if platform_ref.get("issuer_domain") == "hecate":
                        projected_run = await db.get(RunModel, uuid.UUID(platform_ref["id"]))
                        projected = dict(projected_run.projection or {}) if projected_run is not None else {}
                        if projected.get("state") == "succeeded":
                            return projected
                        successors.append({"platform_run": platform_ref["id"], "state": projected.get("state")})
                if projection.get("state") == "succeeded":
                    return projection
                observed = {
                    "delivery_state": delivery.state,
                    "initial": projection.get("state"),
                    "successors": successors,
                }
        await asyncio.sleep(0.1)
    runner_log = ""
    if runner is not None:
        try:
            runner_log = (runner.workdir / "runner.log").read_text(encoding="utf-8", errors="replace")[-3000:]
        except OSError:
            runner_log = "(unavailable)"
    raise AssertionError(
        f"delivery {delivery_id} did not project a succeeded run; observed={observed}; "
        f"business_writes={len(_write_calls(calls))}; runner_log={runner_log}"
    )


@dataclass
class _ManagedFaults:
    confirmed_runs: set[str] = field(default_factory=set)
    lost_effect: dict | None = None
    lost_event_ids: tuple[str, ...] = ()
    event_replay: dict | None = None


class _ModelServer(ThreadingHTTPServer):
    def __init__(self, faults: _ManagedFaults) -> None:
        super().__init__(("127.0.0.1", 0), _ScriptedHandler)
        self.faults = faults
        self.messages: list[list[dict]] = []
        self.confirmed_at_request: list[frozenset[str]] = []
        self.release_final = threading.Event()


class _LoseManagedAcknowledgements(BaseHTTPMiddleware):
    """Lose the second wake and terminal evidence acknowledgements after platform commit."""

    def __init__(self, app, faults: _ManagedFaults) -> None:
        super().__init__(app)
        self._faults = faults

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path not in ("/managed/host/attempts", "/managed/host/commands/effect", "/managed/host/events"):
            return await call_next(request)
        payload = await request.json()
        response = await call_next(request)
        if not 200 <= response.status_code < 300:
            return response
        if path == "/managed/host/attempts":
            self._faults.confirmed_runs.add(payload["local_run_ref"]["id"])
            return response
        if path == "/managed/host/commands/effect":
            if payload.get("command_id") == "sc08-wake-2" and self._faults.lost_effect is None:
                self._faults.lost_effect = payload
                async for _ in response.body_iterator:
                    pass
                return Response(status_code=503)
            return response

        envelopes = payload["envelopes"]
        event_ids = tuple(envelope["event_id"] for envelope in envelopes)
        effect = self._faults.lost_effect or {}
        final_run = (effect.get("successor_run_ref") or {}).get("id")
        drops_terminal = not self._faults.lost_event_ids and any(
            envelope["run_ref"]["id"] == final_run and envelope["payload"].get("state") == "succeeded"
            for envelope in envelopes
        )
        if not drops_terminal and event_ids != self._faults.lost_event_ids:
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        if drops_terminal:
            self._faults.lost_event_ids = event_ids
            return Response(status_code=503)
        self._faults.event_replay = json.loads(body)
        return Response(content=body, status_code=response.status_code, headers=dict(response.headers))


async def _wait_enrollment(sf) -> uuid.UUID:
    from sqlalchemy import select

    from hecate.models.standalone_enrollment import StandaloneEnrollmentModel

    deadline = asyncio.get_running_loop().time() + 20
    while asyncio.get_running_loop().time() < deadline:
        async with sf() as db:
            row = (
                (
                    await db.execute(
                        select(StandaloneEnrollmentModel).where(
                            StandaloneEnrollmentModel.workspace_id == WS,
                            StandaloneEnrollmentModel.deleted.is_(False),
                        )
                    )
                )
                .scalars()
                .first()
            )
            if row is not None:
                return row.id
        await asyncio.sleep(0.1)
    raise AssertionError("the runner never enrolled with the control plane")


async def _opt_in(sf, enrollment_id: uuid.UUID) -> None:
    from hecate.execution.enrollment_resolver import HmacEnrollmentResolver
    from hecate.execution.task_run_registry import TaskRunRegistry

    async with sf() as db:
        resolver = HmacEnrollmentResolver(db, secret_candidates={ROOT_NAME: SECRET})
        await TaskRunRegistry(db, enrollment_resolver=resolver.verify).set_managed_opt_in(
            enrollment_id,
            WS,
            managed_new_runs=True,
            operator_id=ADMIN,
            admitted=True,
            managed_scope=["domain_a"],
        )
        await db.commit()


@pytest.fixture
def isolated_worker_image() -> str:
    image = os.environ.get("HECATE_TEST_ISOLATED_RUNNER_IMAGE")
    if not image:
        message = "Set HECATE_TEST_ISOLATED_RUNNER_IMAGE to the ID of the built runner-isolated image."
        if os.environ.get("CI") == "true":
            pytest.fail(message)
        pytest.skip(message)
    return image


@pytest.fixture(scope="module")
def runner_constraints(tmp_path_factory) -> Path:
    # The worker checks the binding digest, which includes the Deep Agents SDK version.
    constraints = tmp_path_factory.mktemp("sc08-deps") / "constraints.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--package",
            "hecate-runner",
            "--no-dev",
            "--no-emit-workspace",
            "--no-hashes",
            "--quiet",
            "--output-file",
            str(constraints),
        ],
        cwd=runner_harness.REPO_ROOT,
        check=True,
        timeout=60,
    )
    return constraints


@asynccontextmanager
async def _sc08_env(sc08_stack, tmp_path: Path, wheel_dist: Path, isolated_worker_image: str, runner_constraints: Path):
    await sc08_stack["admit"]()
    faults = _ManagedFaults()
    sc08_stack["app"].add_middleware(_LoseManagedAcknowledgements, faults=faults)
    server, server_task, base_url = await serve_over_tcp(sc08_stack["app"])
    env = {"runner": None, "business_server": None, "server": server, "server_task": server_task, "faults": faults}
    model_server = _ModelServer(faults)
    threading.Thread(target=model_server.serve_forever, daemon=True).start()
    env["model_server"] = model_server
    try:
        runner, business_server, calls = runner_harness.start_runner(
            tmp_path,
            manifest_tools=MANIFEST_TOOLS,
            durable=True,
            tool_allowlist=["submit_inventory_update"],
            tool_schemas=TOOL_SCHEMAS,
            control_plane=_control_plane(base_url),
            managed_secret=SECRET,
            dist_dir=wheel_dist,
            constraints_file=runner_constraints,
            model={"backend": "endpoint", "endpoint": f"http://127.0.0.1:{model_server.server_address[1]}/invoke"},
            harness="deepagents",
            deepagents={"isolated_worker_image": isolated_worker_image},
            commit_write=lambda arguments, record: {**record, "quantity": arguments["quantity"]},
        )
        env["runner"] = runner
        env["business_server"] = business_server
        env["calls"] = calls
        enrollment_id = await _wait_enrollment(sc08_stack["session_factory"])
        await _opt_in(sc08_stack["session_factory"], enrollment_id)
        yield env
    finally:
        if env["runner"] is not None:
            env["runner"].stop(kill=True)
        if env["business_server"] is not None:
            runner_harness.stop_business_api(env["business_server"])
        model_server.release_final.set()
        env["server"].should_exit = True
        await env["server_task"]
        model_server.shutdown()
        model_server.server_close()


async def _platform_task_id(session_factory, delivery_id: str) -> uuid.UUID:
    from hecate.models.managed_delivery import ManagedDeliveryModel

    async with session_factory() as db:
        delivery = await db.get(ManagedDeliveryModel, uuid.UUID(delivery_id))
        assert delivery is not None
        return uuid.UUID(delivery.task_ref["id"])


async def test_sc08_deepagents_managed_two_wake_chain(
    isolated_worker_image, runner_constraints, sc08_stack, tmp_path, wheel_dist, monkeypatch
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    async with _sc08_env(sc08_stack, tmp_path, wheel_dist, isolated_worker_image, runner_constraints) as env:
        runner = env["runner"]
        calls = env["calls"]
        delivery_id = await sc08_stack["queue_delivery"]({"input": {"prompt": "sc08 chain"}, "tool_arguments": {}})
        waiting = await _wait_local_waiting(sc08_stack, runner, delivery_id)
        token_1 = waiting["wait"]["wait_token"]
        run_a = waiting["run"]
        original_a = waiting["wait"]["contract_ref"]["invocation_id"]
        # The protected write stayed withheld before the first approval.
        assert len(_write_calls(calls)) == 0

        task_id = await _platform_task_id(sc08_stack["session_factory"], delivery_id)
        # The approval binding is signed through the runner's installed
        # local authority (the same path SC03/SC07 use); the platform wake
        # carries its reference so the managed grant passes the authority
        # gate on the resumed thread.
        approval_ref_1 = runner.approve_wait(token_1, "sc08-authority-1")
        issued = await _issue_wake(
            sc08_stack, task_id, command_id="sc08-wake-1", wait_token=token_1, approval_ref=approval_ref_1
        )
        assert issued.detail == "command persisted for managed host delivery"

        # Successor B adopts run A's pending action under the ORIGINAL
        # identity and dispatches it exactly once, then its own second
        # proposal parks again (the model's next turn repeats the write
        # with new arguments).
        await _wait_command_state(sc08_stack, "sc08-wake-1", {"applied"})
        deadline = asyncio.get_running_loop().time() + 120
        parked_b = None
        while asyncio.get_running_loop().time() < deadline:
            record = await _host_lifecycle_snapshot(runner, delivery_id)
            if (
                record is not None
                and record.get("lifecycle") == "waiting_approval"
                and (record.get("wait") or {}).get("wait_token") not in (None, token_1)
                and not record["wait"].get("consumed")
            ):
                parked_b = record
                break
            await asyncio.sleep(0.1)
        assert parked_b is not None, f"successor B never parked; writes={len(_write_calls(calls))}"
        assert len(_write_calls(calls)) == 1
        assert _write_calls(calls)[0]["arguments"]["quantity"] == 3

        token_2 = parked_b["wait"]["wait_token"]
        run_b = parked_b["run"]
        original_b = parked_b["wait"]["contract_ref"]["invocation_id"]
        assert run_a != run_b and original_a != original_b
        runner = runner.restart(kill_previous=True)
        env["runner"] = runner
        approval_ref_2 = runner.approve_wait(token_2, "sc08-authority-2")
        issued = await _issue_wake(
            sc08_stack, task_id, command_id="sc08-wake-2", wait_token=token_2, approval_ref=approval_ref_2
        )
        assert issued.detail == "command persisted for managed host delivery"

        model = env["model_server"]
        try:
            async with asyncio.timeout(20):
                while len(model.messages) < 5:
                    await asyncio.sleep(0.05)
            running = await _host_lifecycle_snapshot(runner, delivery_id)
            assert running["lifecycle"] == "running"
            run_c = running["run"]
            assert len({run_a, run_b, run_c}) == 3
            assert run_b in model.confirmed_at_request[1]
            assert run_c in model.confirmed_at_request[3]

            live = await _issue_live_input(sc08_stack, task_id)
            assert live.record.state.value == "rejected"
            assert live.record.task_ref.id == str(task_id)
            assert "managed runner hosts do not accept live input" in live.detail
        finally:
            model.release_final.set()

        projected = await _wait_projected_succeeded(sc08_stack, delivery_id, env["runner"], calls)
        assert projected["state"] == "succeeded"
        await _wait_command_state(sc08_stack, "sc08-wake-2", {"applied"})
        # Exactly one dispatch per logical action; no duplicates across the
        # two successor generations or the lost effect receipt.
        quantities = sorted(call["arguments"]["quantity"] for call in _write_calls(calls))
        assert quantities == [3, 5]
        assert len(_write_calls(calls)) == 2
        assert "sc08-live-supplement" not in json.dumps(model.messages)
        await _wait_command_state(sc08_stack, "sc08-live-input", {"rejected"})
        faults = env["faults"]
        assert faults.lost_effect["successor_run_ref"]["id"] == run_c
        async with asyncio.timeout(20):
            while faults.event_replay is None:
                await asyncio.sleep(0.05)
        assert faults.event_replay["projected"] == 0
        assert faults.event_replay["skipped_duplicates"] == len(faults.lost_event_ids)
        final = await _host_lifecycle_snapshot(runner, delivery_id)
        assert final["lifecycle"] == "succeeded"
        assert final["actions"][original_a] == (run_a, "succeeded")
        assert final["actions"][original_b] == (run_b, "succeeded")


async def _host_lifecycle_snapshot(runner, delivery_id: str) -> dict | None:
    from hecate_durable.contracts.references import BackendRef, RefKind
    from hecate_durable.storage import SqlDurableStore

    config = json.loads((runner.profile_dir / "runner.json").read_text(encoding="utf-8"))
    url = (config.get("durable") or {}).get("database_url")
    store = SqlDurableStore(url)
    try:
        task_ref = BackendRef(RefKind.TASK, "managed-host", f"managed-{delivery_id}")
        record = store.get_task_state(task_ref)
        if record is None:
            return None
        run_ref = store.run_for_task(task_ref)
        actions = {}
        for execution_id, entry in (record.extra.get("harness_pending_actions") or {}).items():
            outcome = store.recovery(execution_id).last_outcome
            actions[execution_id] = (entry["run_ref"]["run_id"], outcome.outcome.value if outcome else None)
        return {
            "lifecycle": record.lifecycle_state.value,
            "run": run_ref.id if run_ref is not None else None,
            "wait": record.extra.get("wait"),
            "actions": actions,
        }
    finally:
        store.dispose()
