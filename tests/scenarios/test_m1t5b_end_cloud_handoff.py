"""M1-T5b: end-cloud handoff and long-horizon delivery reference sample.

One reference business task over the real platform assembly covers the
whole chain demanded by the acceptance criteria:

1. an external office entry (the portal REST surface over TCP) submits the
   task and records its Task ID;
2. the terminal goes offline — only the server advances the task, which
   parks persistently at the pending-confirmation point (the field
   provenance guard demands the missing field for the drafted update
   version) with a durable ``waiting_input`` wait;
3. the terminal reconnects and supplies the missing piece (``provide_input``
   补件) bound to the original wait token;
4. the run continues under its original Task/Run binding — no resubmission —
   and exactly one write lands at the controllable test service;
5. the returned write receipt carries the test-service source and the
   result inbox delivers ``result_ready`` with the same Task/Run binding.

The external write points at a controllable test service, so this sample is
``controlled_service_simulation`` evidence: it certifies the handoff
mechanics, never model quality.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_runtime.eventstore import InMemoryEventStore

from hecate.execution.task_control import _background_tasks
from hecate.execution.task_input import TASK_USER_INPUT_SCHEMA_REF
from tests.scenarios.baseline import controller_host_platform as platform_driver
from tests.scenarios.baseline import controller_host_trusted_field_platform as tdriver
from tests.scenarios.baseline import controller_host_trusted_field_spec as tspec
from tests.scenarios.baseline import evidence_taxonomy as taxonomy

pytestmark = pytest.mark.timeout(600)

SERVICE_SOURCE = "controlled-test-service"


class ControlledTestService(ThreadingHTTPServer):
    """The controllable external write target for the handoff sample."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _WriteHandler)
        self.requests: list[dict[str, Any]] = []

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def serve(self) -> threading.Thread:
        thread = threading.Thread(target=self.serve_forever, daemon=True)
        thread.start()
        return thread


class _WriteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - HTTP callback
        return

    def do_POST(self) -> None:  # noqa: N802 - HTTP callback
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        self.server.requests.append({"path": self.path, "body": body})
        payload = json.dumps({"status": "ok", "update_id": "UPD-ENDCLOUD-1", "service_source": SERVICE_SOURCE}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@contextlib.asynccontextmanager
async def _controlled_service():
    service = ControlledTestService()
    thread = service.serve()
    try:
        yield service
    finally:
        service.shutdown()
        thread.join(timeout=5)


class ControlledServiceRegistry(tdriver.TrustedFieldRegistry):
    """Trusted-field registry whose governed write posts to the test service."""

    def __init__(self, service_url: str, **kwargs: Any) -> None:
        super().__init__("input_sourced", **kwargs)
        self.service_url = service_url

    async def execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        if name != tspec.WRITE_TOOL:
            return await super().execute(name, args, context)
        self.business_call_rounds.append(None)
        self.calls.append({"tool": name, "arguments": dict(args)})
        self.write_attempts += 1
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            response = await client.post(f"{self.service_url}/v2/inventory/update", json=dict(args))
        response.raise_for_status()
        receipt = response.json()
        self.side_effects += 1
        self.receipts.append({"tool": name, "arguments": dict(args), "status": "succeeded", "content": receipt})
        return dict(receipt)


async def _parks_quietly(worker: Any, store: Any, task_ref: BackendRef, rounds: int = 3) -> None:
    """Server-side-only progress: the park must survive idle reconcile passes."""

    for _ in range(rounds):
        await worker.reconcile()
        record = await asyncio.to_thread(store.get_task_state, task_ref)
        assert record.lifecycle_state.value == "waiting_input", record.lifecycle_state


async def test_end_cloud_handoff_chain_parks_supplies_and_returns_a_sourced_receipt(tmp_path) -> None:
    async with _controlled_service() as service:
        environment = platform_driver.PlatformEnvironment(tmp_path, f"endcloud-{uuid.uuid4().hex[:8]}")
        gateway = platform_driver._RecordingGateway(tspec.ScriptedTrustedFieldProvider().for_case("input_sourced"))
        registry = ControlledServiceRegistry(service.url)
        patch = platform_driver._SeamPatch(
            registry, gateway, InMemoryEventStore(), tool_definitions=tspec.tool_definitions()
        )
        previous_tasks = set(_background_tasks)
        worker = environment.make_worker()
        try:
            patch.patch()
            agent_id = await environment._seed(
                with_approval_rule=False,
                persona=tspec.SYSTEM_PROMPT,
                config_extra={"field_provenance": tspec.PROFILE_DECLARATION},
            )
            task_ref = None
            run_id = None
            async with tdriver._serve_task_routes(environment, worker) as (client, relay):
                # --- 1. portal submission; the Task ID is recorded ---
                response = await client.post(
                    "/api/tasks",
                    json={
                        "goal": "end-cloud handoff reference sample",
                        "agent_id": str(agent_id),
                        "input": tdriver._submit_payload(),
                        "result_delivery": "rest_inbox",
                    },
                )
                response.raise_for_status()
                refs = response.json()
                task_id = uuid.UUID(refs["task_id"])
                run_id = refs["run_id"]
                task_ref = BackendRef(RefKind.TASK, "hecate", str(task_id))
                assert refs["result_delivery"] == "rest_inbox"
                base_url = str(client.base_url)
                token = client.headers["Authorization"]
                # The terminal session drops; the server side keeps running.
                await client.aclose()

                # --- 2. terminal offline: only the server advances to the durable park ---
                record = await platform_driver._wait_for_state(
                    environment, task_id, {"waiting_input", *platform_driver.TERMINAL_STATES}, worker=worker
                )
                assert record.lifecycle_state.value == "waiting_input", record.extra
                wait = (record.extra or {}).get("wait") or {}
                assert wait["wake_kind"] == "provide_input"
                assert wait.get("wait_token") and wait.get("contract_ref")
                # The park is persisted on disk, not held in memory: a fresh
                # store instance over the same database sees the same wait.
                from hecate_durable.storage import SqlDurableStore

                fresh = SqlDurableStore(f"sqlite:///{environment.db_file}", source="platform")
                try:
                    persisted = await asyncio.to_thread(fresh.get_task_state, task_ref)
                    assert persisted.lifecycle_state.value == "waiting_input"
                    assert persisted.extra["wait"]["wait_token"] == wait["wait_token"]
                finally:
                    fresh.dispose()
                await _parks_quietly(worker, environment.store, task_ref)
                assert registry.side_effects == 0, "no write may land before the supplement"

                # --- 3. terminal reconnects and supplies the missing piece (补件) ---
                async with httpx.AsyncClient(
                    base_url=base_url, headers={"Authorization": token}, timeout=15, trust_env=False
                ) as terminal:
                    notice, cursor = await tdriver._inbox_notice(terminal, relay, task_id, run_id, "input_required")
                    detail = await terminal.get(notice["views"]["task"])
                    detail.raise_for_status()
                    view = detail.json()
                    assert view["wait"]["wait_token"] == wait["wait_token"]
                    supplement = {tspec.PROTECTED_FIELD: tspec.DEFAULT_VALUES["provided"]}
                    response = await terminal.post(
                        notice["views"]["commands"],
                        json={
                            "kind": "provide_input",
                            "command_id": f"provide-input-{uuid.uuid4()}",
                            "expected_revision": view["revision"],
                            "payload": supplement,
                            "payload_schema_ref": TASK_USER_INPUT_SCHEMA_REF,
                            "detail_ns": {"wait_token": view["wait"]["wait_token"]},
                        },
                    )
                    response.raise_for_status()
                    assert response.json()["state"] == "applied"

                    # --- 4. continuation under the original Task/Run binding ---
                    record = await platform_driver._wait_for_state(
                        environment, task_id, platform_driver.TERMINAL_STATES, worker=worker
                    )
                    assert record.lifecycle_state.value == "succeeded", record.extra
                    runs = await environment.run_rows(task_id)
                    assert len(runs) == 1, "the supplement continues the original run; it never starts another"
                    assert str(runs[0].id) == run_id
                    revisions = await asyncio.to_thread(environment.store.list_input_revisions, task_ref)
                    supplied = [
                        revision
                        for revision in revisions
                        if (revision.get("content") or {}).get(tspec.PROTECTED_FIELD)
                        == tspec.DEFAULT_VALUES["provided"]
                        or revision.get(tspec.PROTECTED_FIELD) == tspec.DEFAULT_VALUES["provided"]
                    ]
                    assert supplied, "the supplement is recorded as an input revision"

                    # --- 5. the write receipt carries the controlled test service source ---
                    assert len(service.requests) == 1
                    posted = json.loads(service.requests[0]["body"])
                    assert posted[tspec.PROTECTED_FIELD] == tspec.DEFAULT_VALUES["provided"]
                    actions = await asyncio.to_thread(
                        environment.store.list_run_actions, BackendRef(RefKind.RUN, "hecate", run_id)
                    )
                    write_actions = [
                        action
                        for action in actions
                        if (action.get("intent") or {}).get("action_name") == tspec.WRITE_TOOL
                    ]
                    landed, intercepted = [], []
                    for action in write_actions:
                        payload = action.get("result_payload")
                        if isinstance(payload, str):
                            payload = json.loads(payload)
                        if isinstance(payload, dict) and payload.get("status") == "ok":
                            landed.append(payload)
                        elif isinstance(payload, dict) and payload.get("status") == "input_required":
                            intercepted.append(payload)
                    # Exactly one authorized write landed; the earlier attempt
                    # is preserved as the guard's input_required interception.
                    assert len(landed) == 1, json.dumps(write_actions, default=str)[:2000]
                    assert intercepted and intercepted[0]["contract"]["fields"] == [tspec.PROTECTED_FIELD]
                    receipt_payload = landed[0]
                    assert receipt_payload["service_source"] == SERVICE_SOURCE
                    assert receipt_payload["update_id"] == "UPD-ENDCLOUD-1"

                    # The result inbox delivers the outcome under the same binding.
                    notice, _ = await tdriver._inbox_notice(terminal, relay, task_id, run_id, "result_ready", cursor)
                    assert notice["task_id"] == str(task_id) and notice["run_id"] == run_id

            assert taxonomy.classify(model_call="fixed_script", sample_authorization="none") == (
                taxonomy.CONTROLLED_SERVICE_SIMULATION
            )
        finally:
            stragglers = await platform_driver._cancel_case_tasks(previous_tasks)
            assert stragglers == 0
            patch.unpatch()
            await environment.close()
