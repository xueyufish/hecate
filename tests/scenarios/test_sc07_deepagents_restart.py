"""SC07: the Deep Agents harness on a real runner subprocess.

The durable runner is built from wheels, installed into a fresh venv (no
repo source path), and driven as a real subprocess with the Deep Agents
harness selected by the profile. The model is a scripted local HTTP
endpoint owned by the test process; the business API is the harness's
countable HTTP service. An approval park survives a hard kill with the
frozen binding and committed action intact, and the restarted host
consumes a real approval and finishes the run with one business write.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.scenarios.tools import runner_harness

pytestmark = [
    pytest.mark.skipif(
        not runner_harness.uv_available(),
        reason="uv is required for the clean-install harness",
    )
]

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
TOOL_SCHEMAS = {
    "schemas/read.json": READ_SCHEMA,
    "schemas/write.json": WRITE_SCHEMA,
}
MANIFEST_TOOLS = [
    {"name": "query_inventory", "schema_ref": "schemas/read.json", "permission": "read"},
    {"name": "submit_inventory_update", "schema_ref": "schemas/write.json", "permission": "approval_required"},
]

_TOOL_CALLS = [
    {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": "submit_inventory_update",
            "arguments": json.dumps({"domain": "domain_a", "sku": "SKU-A1", "quantity": 3}),
        },
    }
]


class _ScriptedHandler(BaseHTTPRequestHandler):
    """Thread-based scripted model endpoint: the first call proposes the
    protected action; after any tool result the run answers with the final
    text."""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        messages = body.get("messages") or []
        tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        if len(tool_messages) == 0:
            answer: dict = {"content": "", "tool_calls": _TOOL_CALLS}
        else:
            answer = {"content": "SC07 approved write completed", "finish_reason": "stop"}
        payload = json.dumps(answer).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args) -> None:  # noqa: ARG002
        return None


@pytest.fixture
def harness(tmp_path: Path, recovery_window: str, monkeypatch: pytest.MonkeyPatch):
    # Inject a direct TCP close between the local business stub and runner.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ScriptedHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    model_url = f"http://127.0.0.1:{server.server_address[1]}/invoke"
    committed_quantities: list[int] = []

    def commit_write(arguments: dict, record: dict) -> dict | None:
        committed_quantities.append(arguments["quantity"])
        if recovery_window == "receipt_lost":
            return None
        return {**record, "quantity": arguments["quantity"]}

    runner, business_server, calls = runner_harness.start_runner(
        tmp_path,
        manifest_tools=MANIFEST_TOOLS,
        durable=True,
        tool_allowlist=["query_inventory", "submit_inventory_update"],
        tool_schemas=TOOL_SCHEMAS,
        model={"backend": "endpoint", "endpoint": model_url},
        harness="deepagents",
        commit_write=commit_write,
    )
    stack = {"runner": runner, "calls": calls, "committed_quantities": committed_quantities}
    yield stack
    stack["runner"].stop()
    runner_harness.stop_business_api(business_server)
    server.shutdown()


def _write_calls(calls: list[dict]) -> list[dict]:
    return [c for c in calls if (c.get("arguments") or {}).get("quantity") is not None]


@pytest.mark.parametrize("recovery_window", ["approval", "message_missing", "receipt_lost"])
def test_sc07_deepagents_resumes_approved_action_after_hard_kill(harness, recovery_window: str) -> None:
    """Exercise approved writes across process loss and incomplete recovery evidence."""
    runner = harness["runner"]
    calls = harness["calls"]

    status, body = runner.request(
        "POST",
        "/runs",
        {"input": {"prompt": "sc07 approved write"}, "tool_arguments": {}},
    )
    assert status == 202, body
    run_id = body["run_ref"].rsplit("/", 1)[-1]
    status, waiting = runner.wait_run(run_id)
    assert status == 200 and waiting["status"] == "waiting_approval", waiting
    # The protected write stayed withheld before the approval.
    assert len(_write_calls(calls)) == 0
    token = waiting["wait"]["wait_token"]
    # The durable wait carries the committed action's real arguments.
    contract = waiting["wait"]["contract_ref"]
    assert contract["arguments"]["sku"] == "SKU-A1"
    assert contract["invocation_id"]

    # Preserve the accepted decision while simulating the earlier on-disk
    # checkpoint state where the model's proposal had not reached storage.
    if recovery_window == "message_missing":
        runner.stop(kill=True)
        with closing(sqlite3.connect(runner.workdir / "host.db")) as connection, connection:
            assert connection.execute("SELECT count(*) FROM durable_harness_checkpoint").fetchone()[0] > 1
            connection.execute("DELETE FROM durable_harness_checkpoint WHERE parent_checkpoint_id IS NOT NULL")
    runner = runner.restart(kill_previous=True)
    harness["runner"] = runner
    status, run = runner.request("GET", f"/runs/{run_id}")
    assert status == 200 and run["status"] == "waiting_approval"
    assert len(_write_calls(calls)) == 0

    approval_ref = runner.approve_wait(token, "sc07-authority")
    status, receipt = runner.request(
        "POST",
        f"/runs/{run_id}/resume",
        {"command_id": "sc07-approval", "wait_token": token, "approval_ref": approval_ref},
    )
    assert status == 202 and receipt["state"] == "applied", receipt
    status, finished = runner.wait_run(run_id, timeout=45.0)
    assert status == 200, finished
    if recovery_window == "approval":
        assert finished["status"] == "succeeded", finished
        assert finished["result"]["content"] == "SC07 approved write completed"
    else:
        assert finished["status"] == "reconciliation_required", finished
        runner = runner.restart(kill_previous=True)
        harness["runner"] = runner
        status, final = runner.request("GET", f"/runs/{run_id}")
        assert status == 200 and final["status"] == "reconciliation_required", final
    expected_writes = [] if recovery_window == "message_missing" else [3]
    assert harness["committed_quantities"] == expected_writes
    assert [call["arguments"] for call in _write_calls(calls)] == [
        {"domain": "domain_a", "sku": "SKU-A1", "quantity": quantity} for quantity in expected_writes
    ]
