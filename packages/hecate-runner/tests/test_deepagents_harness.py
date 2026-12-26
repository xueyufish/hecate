"""Deep Agents harness on the runner: real SDK, governed dispatch, recovery.

Covers the M2-T1d migration end to end over the real runner durable
assembly: autonomous tasks drive the actual Deep Agents SDK (never the
legacy controller — asserted by a reverse spy), tool proposals commit
through the governed gateway before the first external side effect,
approvals park durably and resume through the wake grant, same-turn
multi-tool batches keep independent action identities, and a binding
drift blocks the resume with a diagnosable state. The model is a scripted
local HTTP endpoint (the profile's declared backend), not a stub result.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest
from conftest_runner import write_profile
from hecate_durable.contracts.durable import TaskLifecycleState
from hecate_runner.deepagents import HARNESS_TYPE
from hecate_runner.durable import DurableRuntime
from hecate_runner.engine import ExecutionEngine
from hecate_runner.evidence import EvidenceStore
from hecate_runner.profile import load_profile
from hecate_runtime.accepted_action_step import execution_id_for_action


@pytest.fixture(autouse=True)
def _shutdown_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_SHUTDOWN_TOKEN", "shutdown-token-value")


class _ScriptedModelServer:
    """Local HTTP model endpoint scripted by projected position.

    Turn 1 requests the declared tools (one call per scripted entry);
    after the tool results arrive the next call answers with the final
    text. ``turn_calls`` overrides the whole script: entry ``t`` (by tool
    message count) lists that turn's tool calls; past the script the
    endpoint answers with the final text. Requests/answers are recorded
    so tests can assert the harness only decided what the script allowed.
    """

    def __init__(
        self,
        tool_name: str,
        tool_arguments: dict,
        final_text: str,
        *,
        extra_calls: list[tuple[str, dict]] | None = None,
        gate_first_turn: asyncio.Event | None = None,
        first_turn_entered: asyncio.Event | None = None,
        gate_second_turn: asyncio.Event | None = None,
        second_turn_entered: asyncio.Event | None = None,
        turn_calls: list[list[tuple[str, dict]]] | None = None,
        request_calls: list[list[tuple[str, dict]]] | None = None,
        correction_final_text: str | None = None,
        response_texts: dict[int, str] | None = None,
        usage: dict[str, int] | None = None,
    ) -> None:
        self.tool_name = tool_name
        self.tool_arguments = tool_arguments
        self.final_text = final_text
        self.extra_calls = extra_calls or []
        self.gate_first_turn = gate_first_turn
        self.first_turn_entered = first_turn_entered
        self.gate_second_turn = gate_second_turn
        self.second_turn_entered = second_turn_entered
        self.turn_calls = turn_calls
        self.request_calls = request_calls
        self.correction_final_text = correction_final_text
        self.response_texts = response_texts or {}
        self.usage = usage
        self.requests: list[dict] = []
        self.answers: list[dict] = []
        self._server: asyncio.AbstractServer | None = None
        self.url: str = ""

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/invoke"
        return self.url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()  # request line; routing is fixed here
            headers: dict[str, str] = {}
            while True:
                header = await reader.readline()
                if header in (b"\r\n", b"\n", b""):
                    break
                name, _, value = header.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            request = json.loads(body.decode("utf-8"))
            self.requests.append(request)
            messages = request.get("messages") or []
            tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
            script_calls: list[list[tuple[str, dict]]] | None = None
            if self.request_calls is not None:
                position = len(self.requests) - 1  # this request's index
                script_calls = self.request_calls[position] if position < len(self.request_calls) else None
                if script_calls is not None:
                    calls = [
                        {
                            "id": f"call-{index + 1}-{position}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(dict(arguments))},
                        }
                        for index, (name, arguments) in enumerate(script_calls)
                    ]
                    answer = {"content": "", "tool_calls": calls}
                else:
                    if self.gate_second_turn is not None:
                        if self.second_turn_entered is not None:
                            self.second_turn_entered.set()
                        await self.gate_second_turn.wait()
                    answer = {"content": self.final_text}
            elif self.turn_calls is not None:
                turn = len(tool_messages)
                if turn < len(self.turn_calls):
                    calls = [
                        {
                            "id": f"call-{index + 1}-{turn}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(dict(arguments))},
                        }
                        for index, (name, arguments) in enumerate(self.turn_calls[turn])
                    ]
                    answer = {"content": "", "tool_calls": calls}
                else:
                    if self.gate_second_turn is not None:
                        if self.second_turn_entered is not None:
                            self.second_turn_entered.set()
                        await self.gate_second_turn.wait()
                    answer = {"content": self.final_text}
            elif not tool_messages:
                if self.gate_first_turn is not None:
                    if self.first_turn_entered is not None:
                        self.first_turn_entered.set()
                    await self.gate_first_turn.wait()
                calls = [
                    {
                        "id": f"call-{index + 1}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(dict(arguments)),
                        },
                    }
                    for index, (name, arguments) in enumerate(
                        [(self.tool_name, self.tool_arguments), *self.extra_calls]
                    )
                ]
                answer = {"content": "", "tool_calls": calls}
            else:
                if self.gate_second_turn is not None:
                    # Deterministic cancel window: notify the host that the
                    # second model request is in flight, then hold until
                    # released (or until the host cancels the request).
                    if self.second_turn_entered is not None:
                        self.second_turn_entered.set()
                    await self.gate_second_turn.wait()
                answer = {"content": self.final_text}
            if self.correction_final_text is not None and any(
                "continuation_feedback" in str(message.get("content")) for message in messages
            ):
                answer = {"content": self.correction_final_text}
            if len(self.requests) - 1 in self.response_texts:
                answer = {"content": self.response_texts[len(self.requests) - 1]}
            if self.usage is not None:
                answer["usage"] = self.usage
            self.answers.append(answer)
            payload = json.dumps(answer).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        except Exception:  # noqa: BLE001, S110 — connection-level failures end the exchange
            pass
        finally:
            writer.close()


class _BusinessApi:
    """Records every dispatch with its server-verified scope."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, tool_name: str, arguments: dict, principal: str, domains: list[str]) -> dict:
        self.calls.append({"tool": tool_name, "arguments": dict(arguments), "principal": principal})
        return {"status": "ok", "result": f"{tool_name}-result"}


class _ScriptedBusinessApi:
    """Business API scripted by call position, recording every dispatch."""

    def __init__(self, outcomes: list[dict]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def __call__(self, tool_name: str, arguments: dict, principal: str, domains: list[str]) -> dict:
        self.calls.append({"tool": tool_name, "arguments": dict(arguments), "principal": principal})
        index = min(len(self.calls) - 1, len(self.outcomes) - 1)
        return dict(self.outcomes[index])


class _Harness:
    """One runner assembly: durable store + engine (no HTTP surface)."""

    def __init__(self, profile_dir: Path, api: _BusinessApi) -> None:
        self.profile = load_profile(profile_dir)
        self.evidence = EvidenceStore(self.profile.config.evidence_dir)
        self.durable = DurableRuntime(
            _open_durable_store(self.profile.config.durable.database_url),
            workspace=self.profile.config.durable.workspace,
        )
        self.engine = ExecutionEngine(self.profile, self.evidence, api, durable=self.durable)


def _open_durable_store(database_url: str):
    from hecate_durable.storage import SqlDurableStore

    store = SqlDurableStore(database_url)
    store.create_schema()
    return store


@pytest.fixture
def deepagents_profile(tmp_path: Path) -> Path:
    return write_profile(
        tmp_path,
        durable={"database_url": f"sqlite:///{tmp_path / 'deepagents.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
    )


async def _wait_terminal(engine: ExecutionEngine, run_id: str) -> object:
    for _ in range(400):
        candidate = engine.get_state(run_id)
        if candidate is not None and candidate.status in {"succeeded", "failed", "unknown", "cancelled"}:
            return candidate
        await asyncio.sleep(0.05)
    raise AssertionError("run did not reach a terminal status")


@pytest.mark.parametrize("isolated", [False, True])
async def test_deepagents_selects_tools_from_model_answer_and_finishes(
    deepagents_profile, monkeypatch, isolated
) -> None:
    """The autonomous task runs the REAL Deep Agents SDK and never the
    legacy controller; the model's structured choice drives the action."""
    from hecate_runtime import agent_controller as agent_controller_module

    created: list[object] = []
    original_init = agent_controller_module.AgentController.__init__

    def _spy(self, *args, **kwargs) -> None:
        created.append(self)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(agent_controller_module.AgentController, "__init__", _spy)
    api = _BusinessApi()
    image = _test_worker_image() if isolated else None
    monkeypatch.setenv("HECATE_ISOLATION_TEST_SECRET", "synthetic-runner-host-only")
    model_entered, model_release = asyncio.Event(), asyncio.Event()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "CHOSEN-BY-MODEL"},
        "final deepagents answer",
        first_turn_entered=model_entered if isolated else None,
        gate_first_turn=model_release if isolated else None,
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        if image is not None:
            config.setdefault("deepagents", {})["isolated_worker_image"] = image
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        assert state is not None
        if image is not None:
            from hecate_runner.deepagents import thread_ref_for

            async with asyncio.timeout(25):
                while not model_entered.is_set():
                    assert state.status not in {"failed", "unknown", "reconciliation_required"}, state.error
                    await asyncio.sleep(0.05)
            thread = thread_ref_for(state.run_ref.issuer_domain, state.run_ref.id)
            container = await _docker_output(
                "ps", "--filter", f"label=com.hecate.runner.thread={thread}", "--format", "{{.ID}}"
            )
            assert container.strip()
            (inspection,) = json.loads(await _docker_output("inspect", container.strip()))
            assert inspection["Image"] == image
            assert inspection["HostConfig"]["NetworkMode"] == "none"
            assert inspection["HostConfig"]["ReadonlyRootfs"]
            assert inspection["Mounts"] == []
            assert inspection["Config"]["User"] == "65534:65534"
            port = model.url.split(":")[2].split("/")[0]
            assert (
                await _docker_output(
                    "exec",
                    container.strip(),
                    "/usr/bin/env",
                    "-i",
                    "/usr/local/bin/python",
                    "-IB",
                    "-c",
                    "import os, socket, sys\n"
                    "assert os.getuid() == 65534\n"
                    'assert {name for _, name in socket.if_nameindex()} == {"lo"}\n'
                    'assert not os.path.exists("/var/run/docker.sock")\n'
                    'assert b"HECATE_ISOLATION_TEST_SECRET" not in open("/proc/1/environ", "rb").read()\n'
                    "with socket.socket() as connection:\n"
                    "    connection.settimeout(1)\n"
                    '    assert connection.connect_ex(("127.0.0.1", int(sys.argv[1]))) != 0\n'
                    'print("isolated")',
                    port,
                )
                == "isolated\n"
            )
            model_release.set()
        final = await _wait_terminal(engine, run_id)
        assert final.status == "succeeded", final.error
        # The business call used the MODEL's arguments — autonomous choice.
        assert api.calls == [
            {
                "tool": "query_inventory",
                "arguments": {"domain": "domain_a", "sku": "CHOSEN-BY-MODEL"},
                "principal": "app-reader",
            }
        ]
        # Reverse assertion: the legacy controller was never constructed.
        assert created == []
        # The decisions were committed on the Deep Agents surface.
        from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
        from hecate_runtime.accepted_decision import RunRef

        run_ref = harness.durable.store.run_for_task(final.task_ref)
        decisions = await asyncio.to_thread(
            SqlAcceptedDecisionStore(harness.durable.store).list_run_sync,
            RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id),
        )
        surfaces = [record.accepted_output.get("surface") for record in decisions]
        assert surfaces and set(surfaces) == {"deepagents"}
        assert harness.profile.config.harness == HARNESS_TYPE
        await engine.close()
    finally:
        model_release.set()
        await harness.engine.close()
        await model.stop()
        harness.durable.store.dispose()


def _test_worker_image() -> str:
    image = os.environ.get("HECATE_TEST_ISOLATED_RUNNER_IMAGE")
    if not image:
        pytest.skip("build and select the isolated Runner worker image")
    return image


async def _docker_output(*args: str) -> str:
    process = await asyncio.create_subprocess_exec("docker", *args, stdout=asyncio.subprocess.PIPE)
    output, _ = await asyncio.wait_for(process.communicate(), timeout=10)
    assert process.returncode == 0
    return output.decode()


async def test_missing_runner_worker_never_starts_a_local_graph(deepagents_profile, monkeypatch) -> None:
    from hecate_deepagents import DeepAgentsAdapter

    def local_graph(*_args, **_kwargs):
        pytest.fail("required isolation must not fall back to the Runner process")

    monkeypatch.setattr(DeepAgentsAdapter, "_build_agent", local_graph)
    path = deepagents_profile / "runner.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config.setdefault("deepagents", {})["isolated_worker_image"] = "sha256:" + "0" * 64
    path.write_text(json.dumps(config), encoding="utf-8")
    api = _BusinessApi()
    harness = _Harness(deepagents_profile, api)
    try:
        run_id, _ = await harness.engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        final = await asyncio.wait_for(harness.engine.wait_for(run_id), timeout=25)
        assert final.status in {"failed", "unknown", "reconciliation_required"}
        assert "isolated Runner worker" in (final.error or "")
        assert api.calls == []
    finally:
        await harness.engine.close()
        harness.durable.store.dispose()


@pytest.mark.parametrize("second_sku", ["SKU-1", "SKU-2"])
async def test_deepagents_multi_tool_calls_have_distinct_identities(deepagents_profile, second_sku: str) -> None:
    """Each same-turn occurrence has its own action even with identical arguments."""
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "SKU-1"},
        "both reads completed",
        extra_calls=[("query_inventory", {"domain": "domain_a", "sku": second_sku})],
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "check both skus"}}, ("domain_a",))
        assert state is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "succeeded", final.error
        assert [call["arguments"]["sku"] for call in api.calls] == ["SKU-1", second_sku]
        # Two distinct committed action identities on one decision step.
        from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
        from hecate_runtime.accepted_decision import RunRef

        run_ref = harness.durable.store.run_for_task(final.task_ref)
        decisions = await asyncio.to_thread(
            SqlAcceptedDecisionStore(harness.durable.store).list_run_sync,
            RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id),
        )
        batches = [record for record in decisions if len(record.actions) == 2]
        assert batches, "the same-turn batch must commit as one decision with two actions"
        actions = batches[0].actions
        assert len({action.action_key for action in actions}) == 2
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


@pytest.mark.parametrize("isolated", [False, True])
async def test_deepagents_approval_parks_with_zero_effect_and_wake_dispatches_once(
    deepagents_profile,
    isolated,
) -> None:
    """A policy-required approval parks durably with the committed action's
    real arguments in the wait contract; the wake grants exactly one
    dispatch and the resumed thread finishes on the original reasoning."""
    image = _test_worker_image() if isolated else None
    profile_dir = write_profile(
        deepagents_profile.parent / "approval-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'approval.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
        deepagents={"isolated_worker_image": image} if image is not None else None,
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-100", "domain": "domain_a"},
        "ticket submitted and verified",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(profile_dir, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "file the ticket"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        assert api.calls == []  # the protected side effect stayed withheld
        assert [answer.get("tool_calls") is not None for answer in model.answers] == [True]

        task_ref = parked.task_ref
        record = harness.durable.store.get_task_state(task_ref)
        assert record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
        wait = (record.extra or {}).get("wait") or {}
        # The deepagents park carries the committed action's real arguments.
        assert (wait.get("contract_ref") or {}).get("arguments") == {"ticket": "T-100", "domain": "domain_a"}
        assert (wait.get("contract_ref") or {}).get("invocation_id")

        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=wait["wait_token"],
            approval_ref="approval-ticket-1",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        assert engine.resume(task_ref, harness.durable.store.run_for_task(task_ref), {}) is not None
        final = await asyncio.wait_for(engine.wait_for(run_id), timeout=25)
        assert final.status == "succeeded", final.error
        # Exactly one business call: the approved action, never re-dispatched.
        assert api.calls == [
            {
                "tool": "submit_ticket",
                "arguments": {"ticket": "T-100", "domain": "domain_a"},
                "principal": "app-reader",
            }
        ]
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_binding_drift_blocks_resume(deepagents_profile) -> None:
    """A frozen binding that no longer matches this assembly blocks the
    resume with a diagnosable state instead of silently re-homing."""
    profile_dir = write_profile(
        deepagents_profile.parent / "drift-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'drift.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-200", "domain": "domain_a"},
        "ticket submitted and verified",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(profile_dir, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "file the ticket"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        task_ref = parked.task_ref
        record = harness.durable.store.get_task_state(task_ref)
        wait = (record.extra or {}).get("wait") or {}
        # Corrupt the frozen binding: the recorded digest no longer matches
        # what this assembly would freeze (simulated version drift).
        from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

        run_records = attach_harness_run_record_store(harness.durable.store)
        stored = await asyncio.to_thread(run_records.load_by_run_id_sync, run_id)
        assert stored is not None
        # Tamper the frozen binding: the recorded digest no longer matches
        # what this assembly would freeze (simulated version drift).
        import sqlalchemy as sa
        from hecate_durable.storage.models import HarnessRunRecordRow

        with harness.durable.store.session_factory() as session, session.begin():
            row = session.execute(
                sa.select(HarnessRunRecordRow).where(HarnessRunRecordRow.run_id == run_id)
            ).scalar_one()
            row.binding_digest = "0" * 64
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=wait["wait_token"],
            approval_ref="approval-ticket-1",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        assert engine.resume(task_ref, harness.durable.store.run_for_task(task_ref), {}) is not None
        final = None
        for _ in range(400):
            candidate = engine.get_state(run_id)
            if candidate is not None and candidate.status in {
                "succeeded",
                "failed",
                "unknown",
                "reconciliation_required",
            }:
                final = candidate
                break
            await asyncio.sleep(0.05)
        assert final is not None
        # The drift converges on the reconciliation vocabulary with a
        # diagnosable category — never a fabricated business failure.
        assert final.status == "reconciliation_required"
        assert "binding conflict" in str(final.error)
        assert (final.result or {}).get("error_category") == "harness_binding_conflict"
        assert api.calls == []  # nothing dispatched under a drifted binding
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_successor_run_adopts_original_action(deepagents_profile) -> None:
    """A successor run after a wake (new run linkage) dispatches the parked
    action under the ORIGINAL stable identity — one business call, no
    re-commit under a derived id."""
    profile_dir = write_profile(
        deepagents_profile.parent / "successor-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'successor.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-300", "domain": "domain_a"},
        "ticket submitted and verified",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(profile_dir, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "file the ticket"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        assert api.calls == []
        task_ref = parked.task_ref
        record = harness.durable.store.get_task_state(task_ref)
        pending = (record.extra or {}).get("harness_pending_actions") or {}
        original_execution_id = next(iter(pending))
        original_run = harness.durable.store.run_for_task(task_ref)

        # A wake WITHOUT keep_run_linkage requeues the task on a successor
        # run (the managed channel's default): the successor adopts the
        # pending original action instead of re-committing it.
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=record.extra["wait"]["wait_token"],
            approval_ref="approval-ticket-3",
        )
        assert reason is None and receipt.state.value == "applied"
        successor_run = harness.durable.store.run_for_task(task_ref)
        assert successor_run.id != original_run.id
        assert engine.resume(task_ref, successor_run, {}) is not None
        final = None
        for _ in range(400):
            candidate = engine.get_state(successor_run.id)
            if candidate is not None and candidate.status in {
                "succeeded",
                "failed",
                "unknown",
                "reconciliation_required",
            }:
                final = candidate
                break
            await asyncio.sleep(0.05)
        assert final is not None
        assert final.status == "succeeded", final.error
        # Exactly one business call — the adopted ORIGINAL action.
        assert api.calls == [
            {
                "tool": "submit_ticket",
                "arguments": {"ticket": "T-300", "domain": "domain_a"},
                "principal": "app-reader",
            }
        ]
        assert any(
            item.get("role") == "tool" and "submit_ticket-result" in str(item.get("content"))
            for request in model.requests
            for item in request.get("messages", [])
        )
        # The ledger kept ONE identity per logical action, settled under
        # the original run's execution id.
        recovery = await asyncio.to_thread(harness.durable.store.recovery, original_execution_id)
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "succeeded"
        assert not recovery.pending_reconciliation
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


@pytest.mark.parametrize("isolated", [False, True])
async def test_deepagents_user_cancel_stops_reasoning_and_dispatch(deepagents_profile, isolated) -> None:
    """A host cancel terminates the reasoning run mid-flight during a model
    call: the pending turn never produces a new business dispatch, and the
    terminal state, durable task/run records and cancel receipt agree."""
    from hecate_durable.contracts.durable import CommandState
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    second_turn_entered = asyncio.Event()
    release_second_turn = asyncio.Event()
    image = _test_worker_image() if isolated else None
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "SKU-CANCEL"},
        "final answer after cancel",
        gate_second_turn=release_second_turn,
        second_turn_entered=second_turn_entered,
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        if image is not None:
            config.setdefault("deepagents", {})["isolated_worker_image"] = image
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        assert state is not None
        # Deterministically wait until the first tool finished AND the
        # second model HTTP request is actively in flight inside the server.
        await asyncio.wait_for(second_turn_entered.wait(), timeout=10.0)
        assert len(api.calls) == 1
        command_id = f"cancel-{uuid.uuid4()}"
        harness.durable.record_cancel(
            command_id=command_id,
            issuer="app-reader",
            task_ref=state.task_ref,
            run_ref=state.run_ref,
        )
        # Cancel while the model HTTP call is still blocked (do not release
        # the server gate first — cancellation must abort the in-flight call).
        assert engine.request_cancel(run_id, command_id=command_id) is True
        final = await _wait_terminal(engine, run_id)
        assert final.status == "cancelled", final.error
        # Cancelled before any next business effect: still exactly one call.
        assert api.calls == [
            {
                "tool": "query_inventory",
                "arguments": {"domain": "domain_a", "sku": "SKU-CANCEL"},
                "principal": "app-reader",
            }
        ]
        # Terminal state, durable task state, harness run record and cancel
        # command receipt must all agree on cancelled/applied.
        task_record = harness.durable.store.get_task_state(state.task_ref)
        assert task_record is not None
        assert task_record.lifecycle_state is TaskLifecycleState.CANCELLED
        run_record = attach_harness_run_record_store(harness.durable.store).load_by_run_id_sync(run_id)
        assert run_record is not None
        assert run_record["state"] == "cancelled"
        cancel_receipt = harness.durable.store.get(command_id)
        assert cancel_receipt is not None
        assert cancel_receipt.state is CommandState.APPLIED
        await engine.close()
    finally:
        release_second_turn.set()
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_budget_gate_blocks_model_request(deepagents_profile) -> None:
    """Deep Agents model calls obey the same budget gate as every other
    model path: an exhausted reservation blocks before any request."""
    from hecate_governance.usage import BudgetGate
    from hecate_runner.budget import DurableBudgetLedger

    model = _ScriptedModelServer("query_inventory", {"domain": "domain_a", "sku": "A"}, "done")
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        api = _BusinessApi()
        harness = _Harness(deepagents_profile, api)
        ledger = DurableBudgetLedger(harness.durable.store.session_factory, limit=1)
        harness.engine._budget_gate = BudgetGate(ledger)
        run_id, state = await harness.engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        assert state is not None
        final = await _wait_terminal(harness.engine, run_id)
        assert final.status == "failed"
        assert model.requests == []
        assert api.calls == []
        assert await ledger.remaining() == 1
        await harness.engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


def test_deepagents_has_a_distinct_execution_definition(deepagents_profile: Path) -> None:
    """Switching harnesses invalidates the frozen definition of an existing run."""
    original = load_profile(deepagents_profile).execution_definition_digest()
    path = deepagents_profile / "runner.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["harness"] = "controller"
    path.write_text(json.dumps(config), encoding="utf-8")
    explicit_controller = load_profile(deepagents_profile).execution_definition_digest()
    del config["harness"]
    path.write_text(json.dumps(config), encoding="utf-8")

    assert original != explicit_controller
    assert load_profile(deepagents_profile).execution_definition_digest() == explicit_controller


async def test_deepagents_acceptance_failure_has_a_consistent_result(deepagents_profile: Path) -> None:
    """A rejected delivery fails in the result and the durable harness journal."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    harness = _Harness(deepagents_profile, _BusinessApi())
    try:
        run_id, _ = await harness.engine.submit(
            "app-reader",
            {"prompt": "check stock", "output_schema": {"type": "object", "required": ["answer"]}},
            ("domain_a",),
        )
        final = await harness.engine.wait_for(run_id)
        assert final.status == "failed", final.error
        assert final.result is not None
        assert final.result["status"] == "failed"
        await harness.engine.close()
        records = attach_harness_run_record_store(harness.durable.store)
        stored = records.load_by_run_id_sync(run_id)
        assert stored is not None
        assert stored["state"] == "failed"
    finally:
        await harness.engine.close()
        harness.durable.store.dispose()


async def test_deepagents_supplements_delivered_in_order_once_across_restarts(deepagents_profile) -> None:
    """Restore queued and wake-recorded revisions in order on either Run linkage."""
    from datetime import UTC, datetime

    from hecate_durable.contracts.durable import CommandState, ControlCommandKind, ControlCommandRecord

    profile_dir = write_profile(
        deepagents_profile.parent / "supplement-profile",
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'supplement.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
    )
    api = _ScriptedBusinessApi(
        [
            {"status": "input_required", "contract": {"fields": ["sku"]}},
            {"status": "input_required", "contract": {"fields": ["sku"]}},
            {"status": "ok", "result": "stock-read"},
        ]
    )
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "A1"},
        "all inputs consumed",
        request_calls=[
            [("query_inventory", {"domain": "domain_a", "sku": "A1"})],
            [("query_inventory", {"domain": "domain_a", "sku": "A2"})],
        ],
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        def _harness() -> _Harness:
            return _Harness(profile_dir, api)

        harness = _harness()
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_input", parked.status
        assert len(api.calls) == 1
        task_ref = parked.task_ref
        run_ref = harness.durable.store.run_for_task(task_ref)
        parked_wait_token = parked.wait_token

        def _wake(command: str, payload: dict, *, keep: bool) -> None:
            record = harness.durable.store.get_task_state(task_ref)
            wait = (record.extra or {}).get("wait") or {}
            receipt, reason = harness.durable.apply_wake(
                command_id=f"wake-{uuid.uuid4()}",
                kind="provide_input",
                issuer="app-reader",
                task_ref=task_ref,
                run_ref=harness.durable.store.run_for_task(task_ref),
                wait_token=wait["wait_token"],
                input_payload=payload,
                keep_run_linkage=keep,
                controller_loop=True,
            )
            assert reason is None and receipt.state.value == "applied", reason

        # Wake 1 keeps the run linkage: the supplement rides the ORIGINAL
        # reasoning thread (resume path). A fresh engine simulates the
        # restarted process.
        _wake("w1", {"sku": "SUP-1"}, keep=True)
        harness.durable.begin_run(task_ref)
        live_content = {"sku": "SUP-QUEUED"}
        harness.durable.store.record(
            ControlCommandRecord(
                command_id="queued-input",
                kind=ControlCommandKind.PROVIDE_INPUT,
                issuer="app-reader",
                task_ref=task_ref,
                issued_at=datetime.now(UTC).isoformat(),
                state=CommandState.REQUESTED,
                payload={"schema_version": 1, "content": live_content},
                payload_schema_ref="urn:hecate:task-live-input/1",
            )
        )
        harness.durable.store.record_live_input_revision(task_ref, command_id="queued-input", content=live_content)
        harness = _harness()
        engine = harness.engine
        assert engine.resume(task_ref, run_ref, {}) is not None
        # The resumed run replaces the parked state once its coroutine
        # takes the serial slot: poll for the NEW wait (or a terminal
        # status) instead of racing the stale parked entry.
        parked = None
        for _ in range(400):
            candidate = engine.get_state(run_id)
            if candidate is not None and candidate.status in {"succeeded", "failed", "unknown"}:
                parked = candidate
                break
            if (
                candidate is not None
                and candidate.status == "waiting_input"
                and candidate.wait_token is not None
                and candidate.wait_token != parked_wait_token
            ):
                parked = candidate
                break
            await asyncio.sleep(0.05)
        assert parked is not None
        assert parked.status == "waiting_input", parked.status
        assert len(api.calls) == 2

        # Wake 2 creates a SUCCESSOR run: the supplement rides the fresh
        # thread's first checkpoint.
        _wake("w2", {"sku": "SUP-2"}, keep=False)
        successor = harness.durable.store.run_for_task(task_ref)
        assert successor.id != run_ref.id
        finish_reasoning = asyncio.Event()
        model.gate_second_turn = finish_reasoning
        assert engine.resume(task_ref, successor, {}) is not None
        async with asyncio.timeout(10):
            while len(model.requests) < 3:
                await asyncio.sleep(0.02)
        try:
            live_content = {"sku": "SUP-IN-FLIGHT"}
            command_id = "in-flight-input"
            harness.durable.store.record(
                ControlCommandRecord(
                    command_id=command_id,
                    kind=ControlCommandKind.PROVIDE_INPUT,
                    issuer="app-reader",
                    task_ref=task_ref,
                    issued_at=datetime.now(UTC).isoformat(),
                    state=CommandState.REQUESTED,
                    payload={"schema_version": 1, "content": live_content},
                    payload_schema_ref="urn:hecate:task-live-input/1",
                )
            )
            late_revision = harness.durable.store.record_live_input_revision(
                task_ref, command_id=command_id, content=live_content
            )
        finally:
            finish_reasoning.set()
        final = None
        for _ in range(400):
            candidate = engine.get_state(successor.id)
            if candidate is not None and candidate.status in {"succeeded", "failed", "unknown"}:
                final = candidate
                break
            await asyncio.sleep(0.05)
        assert final is not None
        assert final.status == "succeeded", final.error

        # Both supplements reached the model, in order, each exactly once.
        supplement_hits = []
        for request in model.requests:
            for message in request.get("messages") or []:
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str) and "SUP-1" in content:
                    supplement_hits.append("SUP-1")
                if isinstance(content, str) and "SUP-QUEUED" in content:
                    supplement_hits.append("SUP-QUEUED")
                if isinstance(content, str) and "SUP-2" in content:
                    supplement_hits.append("SUP-2")
        assert supplement_hits == ["SUP-1", "SUP-QUEUED", "SUP-2"]
        assert all("SUP-IN-FLIGHT" not in str(request["messages"]) for request in model.requests)
        events = harness.durable.read_execution_events(successor, cursor=0, limit=100)
        undelivered = [
            event["revision_ids"]
            for envelope in events.events
            if (event := envelope.payload.get("event") or {}).get("type") == "input_revisions_undelivered"
        ]
        assert undelivered == [[late_revision]]
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_successor_completes_new_actions_after_adoption(deepagents_profile) -> None:
    """After the successor adopts the pending original action it can still
    commit and dispatch NEW actions under its own durable identity."""
    profile_dir = write_profile(
        deepagents_profile.parent / "successor-new-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'successor-new.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-400", "domain": "domain_a"},
        "ticket and inventory done",
        turn_calls=[
            [("submit_ticket", {"ticket": "T-400", "domain": "domain_a"})],
            [("query_inventory", {"domain": "domain_a", "sku": "NEW"})],
        ],
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(profile_dir, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "file then check"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        task_ref = parked.task_ref
        original_run = harness.durable.store.run_for_task(task_ref)
        record = harness.durable.store.get_task_state(task_ref)
        pending = (record.extra or {}).get("harness_pending_actions") or {}
        original_execution_id = next(iter(pending))

        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=record.extra["wait"]["wait_token"],
            approval_ref="approval-ticket-9",
        )
        assert reason is None and receipt.state.value == "applied"
        successor = harness.durable.store.run_for_task(task_ref)
        assert successor.id != original_run.id
        assert engine.resume(task_ref, successor, {}) is not None
        final = None
        for _ in range(400):
            candidate = engine.get_state(successor.id)
            if candidate is not None and candidate.status in {
                "succeeded",
                "failed",
                "unknown",
                "reconciliation_required",
            }:
                final = candidate
                break
            await asyncio.sleep(0.05)
        assert final is not None
        assert final.status == "succeeded", final.error
        # The adopted original action dispatched once under its ORIGINAL
        # identity, and the NEW action dispatched under the successor's.
        assert [call["tool"] for call in api.calls] == ["submit_ticket", "query_inventory"]
        recovery = await asyncio.to_thread(harness.durable.store.recovery, original_execution_id)
        assert recovery.last_outcome is not None
        assert recovery.last_outcome.outcome.value == "succeeded"
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_artifact_identity_rules(tmp_path: Path) -> None:
    """Signed backend identities bind to their harness: a deep-agents
    artifact refuses the controller binding and vice versa; a foreign
    compat version refuses outright."""
    deepagents_dir = write_profile(
        tmp_path / "da-artifact",
        durable={"database_url": f"sqlite:///{tmp_path / 'da-artifact.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
        backend_type="agent-deep-agents",
        backend_compat_version="1",
    )
    assert load_profile(deepagents_dir) is not None
    # A deep-agents artifact cannot serve the controller binding.
    controller_dir = write_profile(
        tmp_path / "ctl-artifact",
        durable={"database_url": f"sqlite:///{tmp_path / 'ctl-artifact.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="controller",
        backend_type="agent-deep-agents",
        backend_compat_version="1",
    )
    with pytest.raises(Exception, match="deep-agents entry requires"):
        load_profile(controller_dir)
    # A controller artifact cannot serve the deep-agents binding.
    mismatched_dir = write_profile(
        tmp_path / "mismatch",
        durable={"database_url": f"sqlite:///{tmp_path / 'mismatch.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
        backend_type="agent-controller",
        backend_compat_version="1",
    )
    with pytest.raises(Exception, match="controller entry requires"):
        load_profile(mismatched_dir)
    # A foreign compat version refuses before any binding check.
    version_dir = write_profile(
        tmp_path / "version",
        durable={"database_url": f"sqlite:///{tmp_path / 'version.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
        backend_type="agent-deep-agents",
        backend_compat_version="9",
    )
    with pytest.raises(Exception, match="backend_compat_version"):
        load_profile(version_dir)


async def test_deepagents_offload_reference_lifecycle(deepagents_profile) -> None:
    """Offloaded results are readable after a restart under the verified
    identity, refuse foreign domains, refuse missing objects and digest
    mismatches, and an offload failure never duplicates the business
    write."""
    offload_dir = deepagents_profile.parent / "offload-objects"
    profile_dir = write_profile(
        deepagents_profile.parent / "offload-profile",
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'offload.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
        deepagents={"offload_threshold_bytes": 1, "offload_dir": str(offload_dir)},
    )
    big_result = "X" * 4096

    class _BigApi:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def __call__(self, tool_name: str, arguments: dict, principal: str, domains: list[str]) -> dict:
            self.calls.append({"tool": tool_name, "arguments": dict(arguments), "principal": principal})
            return {"status": "ok", "result": {"report": big_result, "domain": "domain_a"}}

    api = _BigApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "BIG"},
        "offload done",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        business = api
        harness = _Harness(profile_dir, business)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "read big"}}, ("domain_a",))
        assert state is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "succeeded", final.error
        assert len(business.calls) == 1
        # The model received a controlled reference, not the raw payload.
        reference = None
        for event in final.events:
            payload = event.get("event") or {}
            if payload.get("type") == "tool_result":
                content = str(payload.get("content") or "")
                if "offloaded" in content and "content_digest" in content:
                    reference = json.loads(content)
        assert reference is not None and reference["object_ref"]

        from hecate_deepagents.offload import content_digest_of

        scan_root = Path("\\\\?\\" + str(offload_dir.resolve())) if os.name == "nt" else offload_dir
        files = [path for path in scan_root.rglob("*") if path.is_file()]
        assert len(files) == 1
        (stored,) = files
        assert stored.suffix == ".bin"
        assert reference["object_ref"] == stored.relative_to(scan_root).as_posix()
        assert reference["content_digest"] == content_digest_of(stored.read_bytes())
        assert not (profile_dir / "offload").exists()

        # Restart: a fresh engine on the same profile reads under the
        # verified identity and the run's verified domains.
        restarted = _Harness(profile_dir, business)
        from hecate_runner.engine import RunState

        read_state = RunState(
            run_id=final.run_id,
            status="succeeded",
            principal="app-reader",
            domains=("domain_a",),
            task_ref=final.task_ref,
            run_ref=final.run_ref,
        )
        payload = await restarted.engine.read_offloaded_reference(read_state, {**reference, "tool": "query_inventory"})
        assert payload == stored.read_bytes()
        assert big_result in payload.decode("utf-8")

        # Foreign domains refuse even with the same principal.
        read_state.domains = ("domain_b",)
        from hecate_deepagents.offload import OffloadAccessDeniedError

        with pytest.raises(OffloadAccessDeniedError):
            await restarted.engine.read_offloaded_reference(read_state, {**reference, "tool": "query_inventory"})
        with pytest.raises(OffloadAccessDeniedError):
            await restarted.engine.read_offloaded_reference(
                read_state, {**reference, "tool": "query_inventory", "source_scopes": ["domain_b"]}
            )

        # A missing object and a digest mismatch refuse instead of degrading.
        from hecate_deepagents.offload import OffloadIntegrityError, OffloadUnavailableError

        read_state.domains = ("domain_a",)
        namespace = reference["object_ref"].rsplit("/", 1)[0]
        missing = {**reference, "object_ref": f"{namespace}/{'0' * 64}.bin"}
        with pytest.raises(OffloadUnavailableError):
            await restarted.engine.read_offloaded_reference(read_state, {**missing, "tool": "query_inventory"})
        tampered = {**reference, "content_digest": "sha256:" + "0" * 64}
        with pytest.raises(OffloadIntegrityError):
            await restarted.engine.read_offloaded_reference(read_state, {**tampered, "tool": "query_inventory"})

        # An offload failure keeps the action fact: the business call ran
        # exactly once per dispatch and the model sees an explicit
        # degradation marker instead of the reference.
        from unittest.mock import patch as _mock_patch

        from hecate_runner.deepagents import RunnerFileOffloadStore

        async def _broken_put(self, namespace: str, payload: bytes, content_type: str) -> str:  # noqa: ARG001
            raise RuntimeError("disk full")

        with _mock_patch.object(RunnerFileOffloadStore, "put", _broken_put):
            second_run = _Harness(profile_dir, business)
            run2_id, state2 = await second_run.engine.submit(
                "app-reader", {"input": {"prompt": "read big again"}}, ("domain_a",)
            )
            assert state2 is not None
            final2 = await _wait_terminal(second_run.engine, run2_id)
            assert final2.status == "succeeded", final2.error
            with pytest.raises(OffloadAccessDeniedError, match="current task namespace"):
                await second_run.engine.read_offloaded_reference(final2, reference)
        assert len(business.calls) == 2  # one new dispatch; no duplicate of the first
        offload_markers = [
            event
            for event in final2.events
            if isinstance((event.get("event") or {}).get("content"), str)
            and "[offload unavailable" in event["event"]["content"]
        ]
        assert offload_markers, "the model must see the explicit offload degradation marker"
        await second_run.engine.close()
        await restarted.engine.close()
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


@pytest.mark.parametrize("isolated", [False, True])
async def test_deepagents_lease_renewal_keeps_long_runs_alive(deepagents_profile, monkeypatch, isolated) -> None:
    """A short dispatch lease stays alive across a multi-turn run: every
    managed model call and governed dispatch renews the fence. Without
    the renewals the fenced checkpoint writes would refuse and the run
    would stop."""
    from hecate_runner import engine as engine_module

    monkeypatch.setattr(engine_module, "_DISPATCH_LEASE_TTL_SECONDS", 0.5)
    image = _test_worker_image() if isolated else None
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "LONG-1"},
        "long run finished",
        request_calls=[
            [("query_inventory", {"domain": "domain_a", "sku": "LONG-1"})],
            [("query_inventory", {"domain": "domain_a", "sku": "LONG-2"})],
        ],
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        if image is not None:
            config.setdefault("deepagents", {})["isolated_worker_image"] = image
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "long run"}}, ("domain_a",))
        assert state is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "succeeded", final.error
        assert len(api.calls) == 2
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_lost_lease_stops_the_superseded_worker(deepagents_profile) -> None:
    """A worker whose dispatch lease was taken over cannot continue: the
    next boundary refuses with a clear diagnostic, no further business
    dispatch happens, and the run keeps its reconciliation reason."""
    release_second_turn = asyncio.Event()
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "TAKEOVER"},
        "should never finish",
        gate_second_turn=release_second_turn,
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        assert state is not None
        for _ in range(200):
            if api.calls:
                break
            await asyncio.sleep(0.05)
        assert len(api.calls) == 1
        # A takeover worker takes the dispatch lease while the old worker
        # is parked on the model's gated turn.
        handle = state.controller_lease
        assert handle is not None
        engine._durable.store.leases.release(handle.lease_key, handle.holder, fencing_token=handle.fencing_token)
        takeover = engine._durable.store.leases.acquire(handle.lease_key, "takeover-worker", 120)
        assert takeover is not None and takeover.fencing_token > handle.fencing_token
        release_second_turn.set()
        final = await _wait_terminal(engine, run_id)
        # The superseded worker's next fenced boundary refuses: no second
        # dispatch, and the reconciliation reason names the stale fence.
        assert len(api.calls) == 1
        assert final.status in {"failed", "unknown"}, final.status
        assert "fencing token" in str(final.error) and "stale" in str(final.error)
        assert final.needs_reconciliation is True
        await engine.close()
    finally:
        release_second_turn.set()
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_cross_turn_same_args_dispatch_each_once(deepagents_profile) -> None:
    """Two INDEPENDENT turns proposing identical content are two business
    actions: the durable turn boundary (committed decision count) keeps
    new turns from being mistaken for replays."""
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "SAME"},
        "both turns done",
        request_calls=[
            [("query_inventory", {"domain": "domain_a", "sku": "SAME"})],
            [("query_inventory", {"domain": "domain_a", "sku": "SAME"})],
        ],
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "read twice"}}, ("domain_a",))
        assert state is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "succeeded", final.error
        # Each turn dispatched its own action: the business side saw two.
        assert len(api.calls) == 2
        assert api.calls[0]["arguments"] == api.calls[1]["arguments"]
        # The two turns carry distinct durable identities.
        from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
        from hecate_runtime.accepted_decision import RunRef

        run_ref = harness.durable.store.run_for_task(final.task_ref)
        decisions = await asyncio.to_thread(
            SqlAcceptedDecisionStore(harness.durable.store).list_run_sync,
            RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id),
        )
        batches = [record for record in decisions if len(record.actions) == 1]
        assert len(batches) == 2
        execution_ids = {
            execution_id_for_action(
                RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id),
                record.decision_step_id,
                record.actions[0].action_key,
            )
            for record in batches
        }
        assert len(execution_ids) == 2
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_consecutive_successors_recover_each_runs_actions(deepagents_profile) -> None:
    """Consecutive managed successor linkages: each run's pending actions
    recover under their OWN original identity, and settled receipts from
    earlier runs replay read-only instead of re-dispatching."""
    profile_dir = write_profile(
        deepagents_profile.parent / "chain-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'chain.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-CHAIN-1", "domain": "domain_a"},
        "chain complete",
        request_calls=[
            [("submit_ticket", {"ticket": "T-CHAIN-1", "domain": "domain_a"})],
            [("submit_ticket", {"ticket": "T-CHAIN-1", "domain": "domain_a"})],
            [("submit_ticket", {"ticket": "T-CHAIN-2", "domain": "domain_a"})],
            [("submit_ticket", {"ticket": "T-CHAIN-2", "domain": "domain_a"})],
        ],
    )
    await model.start()
    engines: list[ExecutionEngine] = []
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        def _engine() -> ExecutionEngine:
            profile = load_profile(profile_dir)
            evidence = EvidenceStore(profile.config.evidence_dir)
            durable = DurableRuntime(
                _open_durable_store(profile.config.durable.database_url),
                workspace=profile.config.durable.workspace,
            )
            return ExecutionEngine(profile, evidence, api, durable=durable)

        engine = _engine()
        engines = [engine]
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "chain"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        task_ref = parked.task_ref

        async def _wake_and_resume(command: str) -> tuple[str, object, ExecutionEngine]:
            record = engine._durable.store.get_task_state(task_ref)
            wait = (record.extra or {}).get("wait") or {}
            receipt, reason = engine._durable.apply_wake(
                command_id=f"wake-{uuid.uuid4()}",
                kind="resume",
                issuer="app-reader",
                task_ref=task_ref,
                run_ref=engine._durable.store.run_for_task(task_ref),
                wait_token=wait["wait_token"],
                approval_ref=f"approval-{command}",
            )
            assert reason is None and receipt.state.value == "applied", reason
            successor = engine._durable.store.run_for_task(task_ref)
            next_engine = _engine()
            engines.append(next_engine)
            assert next_engine.resume(task_ref, successor, {}) is not None
            for _ in range(400):
                candidate = next_engine.get_state(successor.id)
                if candidate is not None and candidate.status in {
                    "succeeded",
                    "failed",
                    "unknown",
                    "reconciliation_required",
                    "waiting_approval",
                }:
                    return successor.id, candidate, next_engine
                await asyncio.sleep(0.05)
            raise AssertionError("successor did not settle")

        # First wake: the successor adopts run A's pending action, dispatches
        # it, then its own SECOND proposal parks again.
        successor_b, parked_b, engine_b = await _wake_and_resume("w1")
        assert parked_b.status == "waiting_approval", parked_b.status
        assert len(api.calls) == 1
        # Second wake: a third run adopts run B's pending action; run A's
        # settled receipt replays read-only.
        successor_c, parked_c, engine_c = await _wake_and_resume("w2")
        assert parked_c.status == "succeeded", parked_c.status
        assert [call["arguments"]["ticket"] for call in api.calls] == ["T-CHAIN-1", "T-CHAIN-2"]
        for pending_engine in engines:
            await pending_engine.close()
    finally:
        await model.stop()
        for pending_engine in engines:
            await pending_engine.close()


async def test_deepagents_offload_read_via_reasoning_tool(deepagents_profile) -> None:
    """SAME-task restart: the resumed reasoning re-hydrates an offloaded
    result through the host's read_offloaded_result tool - the model
    receives the BOUNDED view (source scopes, untrusted marker,
    digest-verified preview), the approved write dispatches exactly once,
    and the full payload never re-enters the context (no offload loop)."""
    profile_dir = write_profile(
        deepagents_profile.parent / "offload-read-profile",
        allowlist=["query_inventory", "submit_ticket"],
        with_approval_tool=True,
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'offload-read.db'}", "workspace": "ws-a"},
        controller_loop=True,
        harness="deepagents",
        deepagents={"offload_threshold_bytes": 64},
    )
    big_result = "Y" * 4096

    class _BigApi:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def __call__(self, tool_name: str, arguments: dict, principal: str, domains: list[str]) -> dict:
            self.calls.append({"tool": tool_name, "arguments": dict(arguments), "principal": principal})
            return {"status": "ok", "result": {"report": big_result, "domain": "domain_a"}}

    business = _BigApi()
    reference_holder: dict = {}
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "BIG"},
        "rehydrated and done",
        request_calls=[
            [("query_inventory", {"domain": "domain_a", "sku": "BIG"})],
            [("submit_ticket", {"ticket": "T-REH", "domain": "domain_a"})],
        ],
    )
    await model.start()
    harness: _Harness | None = None
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(profile_dir, business)
        engine = harness.engine
        run_id, state = await engine.submit("app-reader", {"input": {"prompt": "read big"}}, ("domain_a",))
        assert state is not None
        parked = await engine.wait_for(run_id)
        assert parked.status == "waiting_approval", parked.status
        # The big read dispatched once and its oversized result left the
        # context as a controlled reference.
        assert len(business.calls) == 1
        for event in parked.events:
            payload = event.get("event") or {}
            if payload.get("type") == "tool_result" and "offloaded" in str(payload.get("content") or ""):
                reference_holder["reference"] = json.loads(
                    str(payload.get("content")).split(" [offload unavailable")[0]
                )
        assert "reference" in reference_holder
        reference = {
            key: value
            for key, value in reference_holder["reference"].items()
            if key in ("object_ref", "content_digest", "source_scopes")
        }
        # The third turn re-hydrates the captured reference: append the
        # scripted read AFTER the reference is known (the server reads the
        # script at serve time).
        model.request_calls.append(
            [
                (
                    "read_offloaded_result",
                    {
                        "object_ref": reference["object_ref"],
                        "content_digest": reference["content_digest"],
                        "source_scopes": list(reference["source_scopes"]),
                    },
                )
            ]
        )

        # SAME-task wake: the resumed thread re-opens the checkpointed
        # reasoning, the approved write dispatches once, then the model
        # re-hydrates the reference through the reasoning tool.
        record = harness.durable.store.get_task_state(parked.task_ref)
        wait = (record.extra or {}).get("wait") or {}
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=parked.task_ref,
            run_ref=harness.durable.store.run_for_task(parked.task_ref),
            wait_token=wait["wait_token"],
            approval_ref="approval-rehydrate",
            keep_run_linkage=True,
            controller_loop=True,
        )
        assert reason is None and receipt.state.value == "applied", reason
        assert harness.durable.store.run_for_task(parked.task_ref) == parked.run_ref
        await engine.close()
        harness.durable.store.dispose()

        harness = _Harness(profile_dir, business)
        engine = harness.engine
        assert engine.resume(parked.task_ref, parked.run_ref, {}) is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "succeeded", final.error
        assert [call["tool"] for call in business.calls] == ["query_inventory", "submit_ticket"]
        assert business.calls[1]["arguments"]["ticket"] == "T-REH"

        # The model saw the BOUNDED view (markers + preview), never the
        # full payload, and no re-offload loop happened.
        read_call_id = model.answers[2]["tool_calls"][0]["id"]
        tool_results = [
            message
            for request in model.requests[3:]
            for message in request["messages"]
            if message.get("role") == "tool" and message.get("tool_call_id") == read_call_id
        ]
        assert len(tool_results) == 1
        result_message = json.loads(tool_results[0]["content"])
        view = json.loads(result_message["content"])
        assert view["object_ref"] == reference["object_ref"]
        assert view["content_digest"] == reference["content_digest"]
        assert view["source_scopes"] == ["domain_a"]
        assert view["untrusted_data"] is True
        assert "Y" * 100 in view["preview"]
        assert len(view["preview"]) <= 400
        assert all(big_result not in str(request["messages"]) for request in model.requests)
        assert all(event["type"] != "input_revisions_undelivered" for event in final.events)
        await engine.close()
    finally:
        await model.stop()
        if harness is not None:
            harness.durable.store.dispose()


async def test_ambiguous_gateway_failure_after_business_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gateway 503 leaves a write unknown while a read remains retryable."""
    import httpx
    from hecate_runner.tools import BusinessApiToolDispatcher

    transport = httpx.MockTransport(lambda request: httpx.Response(503, request=request))
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=transport, **kwargs))

    dispatcher = BusinessApiToolDispatcher("http://business.invalid")
    arguments = {"domain": "domain_a", "sku": "A1", "quantity": 1}
    write = await dispatcher("submit_inventory_update", arguments, "reader", ["domain_a"])
    read = await dispatcher("query_inventory", arguments, "reader", ["domain_a"])
    assert write["status"] == "unknown"
    assert read["status"] == "transient"


async def test_deepagents_harness_requires_controller_loop(tmp_path: Path) -> None:
    """The Deep Agents harness is an autonomous-mode binding: selecting it
    without the controller loop fails profile validation."""
    profile_dir = write_profile(
        tmp_path,
        durable={"database_url": f"sqlite:///{tmp_path / 'invalid.db'}", "workspace": "ws-a"},
        harness="deepagents",
    )
    with pytest.raises(Exception, match="harness 'deepagents' requires controller_loop"):
        load_profile(profile_dir)


async def test_deepagents_expired_deadline_blocks_reasoning_and_dispatch(deepagents_profile: Path) -> None:
    """P1-1: an already-expired controller.deadline blocks model calls and tool
    dispatch AND persists failed terminal state and harness run record."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "SKU-EXPIRED"},
        "should never run",
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit(
            "app-reader",
            {
                "prompt": "check stock",
                "controller": {"deadline": "2020-01-01T00:00:00+00:00"},
            },
            ("domain_a",),
        )
        assert state is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "failed"
        assert final.result is not None
        assert final.result["error_category"] == "controller_deadline"
        assert model.requests == []
        assert api.calls == []
        # Durable task state and harness run record must both persist failed.
        task_record = harness.durable.store.get_task_state(state.task_ref)
        assert task_record is not None
        assert task_record.lifecycle_state is TaskLifecycleState.FAILED
        run_record = attach_harness_run_record_store(harness.durable.store).load_by_run_id_sync(run_id)
        assert run_record is not None
        assert run_record["state"] == "failed"
        await engine.close()
    finally:
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_max_turns_enforced_and_capped_by_profile(deepagents_profile: Path) -> None:
    """P1-1: controller.max_turns=1 stops after one model call, and profile
    max_model_calls remains an upper bound when controller.max_turns is higher."""
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "SKU-LIMIT"},
        "should not reach second call",
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        engine = harness.engine
        run_id, state = await engine.submit(
            "app-reader",
            {"prompt": "check stock", "controller": {"max_turns": 1}},
            ("domain_a",),
        )
        assert state is not None
        final = await _wait_terminal(engine, run_id)
        assert final.status == "failed"
        assert final.result is not None
        assert final.result["error_category"] == "controller_max_turns"
        assert len(model.requests) == 1
        await engine.close()
        harness.durable.store.dispose()

        # Profile ceiling: profile.deepagents.max_model_calls=1 caps a larger task max_turns=5.
        capped_dir = write_profile(
            deepagents_profile.parent / "capped-profile",
            durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'capped.db'}", "workspace": "ws-a"},
            controller_loop=True,
            harness="deepagents",
            deepagents={"max_model_calls": 1},
        )
        capped_path = capped_dir / "runner.json"
        capped_cfg = json.loads(capped_path.read_text(encoding="utf-8"))
        capped_cfg["model"] = {"backend": "endpoint", "endpoint": model.url}
        capped_path.write_text(json.dumps(capped_cfg), encoding="utf-8")
        model.requests.clear()
        api_capped = _BusinessApi()
        harness_capped = _Harness(capped_dir, api_capped)
        run2_id, state2 = await harness_capped.engine.submit(
            "app-reader",
            {"prompt": "check stock", "controller": {"max_turns": 5}},
            ("domain_a",),
        )
        assert state2 is not None
        final2 = await _wait_terminal(harness_capped.engine, run2_id)
        assert final2.status == "failed"
        assert len(model.requests) == 1
        await harness_capped.engine.close()
        harness_capped.durable.store.dispose()
    finally:
        await model.stop()


async def test_deepagents_cumulative_limits_and_deadline_survive_wake_and_successor(
    deepagents_profile: Path,
) -> None:
    """P1-1: approval waits, restarts, and successor runs never reset
    cumulative model call limits or the original absolute deadline."""
    from datetime import UTC, datetime, timedelta

    profile_dir = write_profile(
        deepagents_profile.parent / "cum-limit-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'cum-limit.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-LIMIT", "domain": "domain_a"},
        "should never finish",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        # 1) Cumulative max_turns=1 across approval wake (same-run resume).
        harness = _Harness(profile_dir, api)
        run_id, state = await harness.engine.submit(
            "app-reader",
            {"prompt": "file ticket", "controller": {"max_turns": 1}},
            ("domain_a",),
        )
        assert state is not None
        parked = await harness.engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        assert len(model.requests) == 1
        task_ref = parked.task_ref
        record = harness.durable.store.get_task_state(task_ref)
        wait = (record.extra or {}).get("wait") or {}
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=wait["wait_token"],
            approval_ref="approval-cum-1",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        await harness.engine.close()
        harness.durable.store.dispose()

        restarted = _Harness(profile_dir, api)
        assert restarted.engine.resume(task_ref, parked.run_ref, {}) is not None
        final = await _wait_terminal(restarted.engine, run_id)
        assert final.status == "failed"
        assert final.result is not None
        assert final.result["error_category"] == "controller_max_turns"
        # Approved action ran once, but NO second model call was allowed.
        assert len(api.calls) == 1
        assert len(model.requests) == 1
        await restarted.engine.close()
        restarted.durable.store.dispose()

        # 2) Successor run after wake also inherits the original absolute deadline.
        model.requests.clear()
        api_dl = _BusinessApi()
        harness_dl = _Harness(profile_dir, api_dl)
        short_deadline = (datetime.now(UTC) + timedelta(seconds=1.5)).isoformat()
        run_dl_id, state_dl = await harness_dl.engine.submit(
            "app-reader",
            {"prompt": "file ticket with deadline", "controller": {"deadline": short_deadline}},
            ("domain_a",),
        )
        assert state_dl is not None
        parked_dl = await harness_dl.engine.wait_for(run_dl_id)
        assert parked_dl.status == "waiting_approval"
        # Wait until the original absolute deadline has passed while parked.
        await asyncio.sleep(1.7)
        rec_dl = harness_dl.durable.store.get_task_state(parked_dl.task_ref)
        wait_dl = (rec_dl.extra or {}).get("wait") or {}
        receipt_dl, reason_dl = harness_dl.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=parked_dl.task_ref,
            wait_token=wait_dl["wait_token"],
            approval_ref="approval-dl-1",
            keep_run_linkage=False,
        )
        assert reason_dl is None and receipt_dl.state.value == "applied"
        successor = harness_dl.durable.store.run_for_task(parked_dl.task_ref)
        assert successor.id != parked_dl.run_ref.id
        assert harness_dl.engine.resume(parked_dl.task_ref, successor, {}) is not None
        final_dl = await _wait_terminal(harness_dl.engine, successor.id)
        assert final_dl.status == "failed"
        assert final_dl.result is not None
        assert final_dl.result["error_category"] == "controller_deadline"
        assert len(model.requests) == 1  # zero new model calls on successor
        assert api_dl.calls == []  # zero tool dispatches after deadline
        await harness_dl.engine.close()
        harness_dl.durable.store.dispose()
    finally:
        await model.stop()


async def test_deepagents_invalid_controller_policies_fail_fast(deepagents_profile: Path) -> None:
    """Malformed policies and non-readonly observations cannot execute."""
    harness = _Harness(deepagents_profile, _BusinessApi())
    try:
        with pytest.raises(ValueError, match="unknown no-progress declaration fields"):
            await harness.engine.submit(
                "app-reader",
                {"prompt": "check stock", "controller": {"no_progress": {"max_idle_turns": 2}}},
                ("domain_a",),
            )
        with pytest.raises(ValueError, match="confirmed read-only"):
            await harness.engine.submit(
                "app-reader",
                {
                    "prompt": "check stock",
                    "controller": {"no_progress": {"limit": 2, "observations": ["submit_ticket"]}},
                },
                ("domain_a",),
            )
        with pytest.raises(ValueError, match="requires a declared acceptance"):
            await harness.engine.submit(
                "app-reader",
                {"prompt": "check stock", "controller": {"continuation": {"max_continuations": 1}}},
                ("domain_a",),
            )
    finally:
        await harness.engine.close()
        harness.durable.store.dispose()


@pytest.mark.parametrize("observations", [["A", "A"], ["A", "B", "B"]])
async def test_deepagents_no_progress_repeated_facts_stop(deepagents_profile: Path, observations: list[str]) -> None:
    """Fresh IDs cannot bypass the bound, but changing real facts starts another observation window."""
    api = _ScriptedBusinessApi([{"status": "ok", "result": fact} for fact in observations])
    arguments = {"domain": "domain_a", "sku": "SAME"}
    model = _ScriptedModelServer(
        "query_inventory",
        arguments,
        "unexpected",
        request_calls=[[("query_inventory", arguments)] for _ in observations],
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        try:
            run_id, _ = await harness.engine.submit(
                "app-reader",
                {
                    "input": {"prompt": "repeat"},
                    "controller": {"no_progress": {"limit": 2, "observations": ["query_inventory"]}},
                },
                ("domain_a",),
            )
            final = await _wait_terminal(harness.engine, run_id)
            assert final.status == "failed", final.error
            assert final.result is not None, final.error
            assert final.result["error_category"] == "no_progress_limit", final.result
            assert final.result["no_progress"]["consecutive_turns"] == 2
            assert len(api.calls) == len(observations)
            assert len(model.answers) == len(observations)
            persisted = harness.durable.read_result(final.task_ref, final.run_ref)
            assert persisted is not None
            assert persisted["no_progress"] == final.result["no_progress"]
            actions = harness.durable.store.list_run_actions(final.run_ref)
            assert all(action["intent"]["side_effect_class"] == "readonly" for action in actions)
            assert len(actions) == len(observations)
            # An altered terminal projection cannot override durable
            # decision and action evidence on an HTTP result read.
            persisted["no_progress"]["observation_sha256"] = "0" * 64
            harness.durable.store.update_task_extra(final.task_ref, {"result": persisted})
            with pytest.raises(ValueError, match="does not match its ledger facts"):
                harness.durable.read_result(final.task_ref, final.run_ref)
        finally:
            await harness.engine.close()
            harness.durable.store.dispose()
    finally:
        await model.stop()


@pytest.mark.parametrize(
    "correction, expected_status, expected_attempts, max_turns",
    [("verified", "succeeded", 1, 6), ("still incomplete", "failed", 2, 6), ("verified", "failed", 0, 1)],
)
async def test_deepagents_bounded_continuation(
    deepagents_profile: Path, correction: str, expected_status: str, expected_attempts: int, max_turns: int
) -> None:
    """Correction consumes only the declared budget and remains on the same durable run."""
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory", {}, "incomplete", request_calls=[], correction_final_text=correction
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, api)
        try:
            run_id, _ = await harness.engine.submit(
                "app-reader",
                {
                    "prompt": "verify",
                    "controller": {"max_turns": max_turns, "continuation": {"max_continuations": 2}},
                    "acceptance": {"required_checks": [{"kind": "content_contains", "value": "verified"}]},
                },
                ("domain_a",),
            )
            final = await _wait_terminal(harness.engine, run_id)
            assert final.status == expected_status, final.error
            task = harness.durable.store.get_task_state(final.task_ref)
            assert len((task.extra.get("continuation") or {}).get("attempts", [])) == expected_attempts
            assert task.extra["harness_model_calls"] == expected_attempts + 1
            assert len(model.answers) == expected_attempts + 1
            assert len(api.calls) == 0
            assert final.result["acceptance"]["status"] == (
                "passed" if expected_status == "succeeded" else "acceptance_failed"
            )
        finally:
            await harness.engine.close()
            harness.durable.store.dispose()
    finally:
        await model.stop()


@pytest.mark.parametrize("blocker", ["budget", "budget_race", "cancellation", "authorization"])
async def test_deepagents_correction_admission_boundaries(deepagents_profile: Path, blocker: str, monkeypatch) -> None:
    """Known budget exhaustion, cancel and revoked trust cannot issue a correction model request."""
    from hecate_durable.harness_continuation import DurableHarnessContinuation
    from hecate_governance.usage import BudgetGate
    from hecate_runner.budget import DurableBudgetLedger

    model = _ScriptedModelServer(
        "query_inventory", {}, "incomplete", request_calls=[], correction_final_text="verified"
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, _BusinessApi())
        try:
            if blocker == "budget":
                harness.engine._budget_gate = BudgetGate(
                    DurableBudgetLedger(harness.durable.store.session_factory, limit=4096)
                )
            elif blocker == "budget_race":
                from hecate_governance.usage import ReservationStatus

                gate = BudgetGate(DurableBudgetLedger(harness.durable.store.session_factory, limit=8192))
                harness.engine._budget_gate = gate
                candidate = DurableHarnessContinuation.candidate

                async def reserve_after_trigger(self, *args, **kwargs):
                    result = await candidate(self, *args, **kwargs)
                    if result[2] is not None:
                        assert (await gate.ensure_budget("competing-task", 6000)).status is ReservationStatus.RESERVED
                    return result

                monkeypatch.setattr(DurableHarnessContinuation, "candidate", reserve_after_trigger)
            elif blocker == "cancellation":
                candidate = DurableHarnessContinuation.candidate

                async def cancel_after_trigger(self, *args, **kwargs):
                    result = await candidate(self, *args, **kwargs)
                    if result[2] is not None:
                        assert harness.engine.request_cancel(self.run_ref.run_id)
                    return result

                monkeypatch.setattr(DurableHarnessContinuation, "candidate", cancel_after_trigger)
            else:
                candidate = DurableHarnessContinuation.candidate

                async def revoke_after_trigger(self, *args, **kwargs):
                    result = await candidate(self, *args, **kwargs)
                    if result[2] is not None:
                        monkeypatch.setattr(harness.engine, "_trust_revocation", lambda *_: RuntimeError("revoked"))
                    return result

                monkeypatch.setattr(DurableHarnessContinuation, "candidate", revoke_after_trigger)
            run_id, _ = await harness.engine.submit(
                "app-reader",
                {
                    "prompt": "verify",
                    "controller": {"max_turns": 6, "continuation": {"max_continuations": 2}},
                    "acceptance": {"required_checks": [{"kind": "content_contains", "value": "verified"}]},
                },
                ("domain_a",),
            )
            final = await _wait_terminal(harness.engine, run_id)
            task = harness.durable.store.get_task_state(final.task_ref)
            assert len(model.requests) == 1
            assert task.extra["harness_model_calls"] == 1
            attempts = (task.extra.get("continuation") or {}).get("attempts", [])
            assert len(attempts) == (0 if blocker == "budget" else 1)
            if blocker == "cancellation":
                assert final.status == "cancelled"
            else:
                assert final.status == "failed", final.error
                assert final.result["content"] == "incomplete"
                assert final.result["acceptance"]["status"] == "acceptance_failed"
        finally:
            await harness.engine.close()
            harness.durable.store.dispose()
    finally:
        await model.stop()


@pytest.mark.parametrize("blocker", ["durable_cancel", "deadline", "trust"])
async def test_deepagents_final_provider_gate_after_accounting(
    deepagents_profile: Path, blocker: str, monkeypatch
) -> None:
    """A request refused after provisional durable accounting retains no extra provider call or budget hold."""
    from datetime import UTC, datetime, timedelta

    from hecate_durable.contracts.durable import CommandState
    from hecate_durable.harness_metrics import DurableHarnessMetrics
    from hecate_governance.usage import BudgetGate
    from hecate_runner import deepagents as deepagents_module
    from hecate_runner.budget import DurableBudgetLedger
    from hecate_runner.runtime_trust import RevocationRefusal, RuntimeTrustRevokedError

    model = _ScriptedModelServer(
        "query_inventory",
        {},
        "incomplete",
        request_calls=[],
        correction_final_text="verified",
        usage={"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100},
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        harness = _Harness(deepagents_profile, _BusinessApi())
        other = DurableRuntime(
            _open_durable_store(harness.profile.config.durable.database_url), workspace=harness.durable.workspace
        )
        ledger = DurableBudgetLedger(harness.durable.store.session_factory, limit=8192)
        harness.engine._budget_gate = BudgetGate(ledger)
        begin = DurableHarnessMetrics.begin
        require = harness.engine._require_model_trust
        blocked = False
        cancel_id = f"cross-worker-{uuid.uuid4()}"
        deadline = datetime.now(UTC) + timedelta(minutes=5)

        class FinalClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (
                    (deadline + timedelta(seconds=1)).astimezone(tz)
                    if blocked and blocker == "deadline"
                    else datetime.now(tz)
                )

        if blocker == "deadline":
            monkeypatch.setattr(deepagents_module, "datetime", FinalClock)

        def trust_at_provider(state, call_site):
            if blocked and blocker == "trust":
                raise RuntimeTrustRevokedError(
                    RevocationRefusal("revoked at provider", "publisher", "key", "a" * 64, "artifact")
                )
            return require(state, call_site)

        monkeypatch.setattr(harness.engine, "_require_model_trust", trust_at_provider)

        def block_after_begin(metrics, *args, **kwargs):
            nonlocal blocked
            begin(metrics, *args, **kwargs)
            if metrics.snapshot()[0] == 2 and not blocked:
                blocked = True
                if blocker == "durable_cancel":
                    run = other.store.run_for_task(metrics.task_ref)
                    cmd = other.record_cancel(
                        command_id=cancel_id, issuer="app-reader", task_ref=metrics.task_ref, run_ref=run
                    )
                    assert cmd.state is CommandState.REQUESTED
                    assert not harness.engine.get_state(run.id).cancel_requested

        monkeypatch.setattr(DurableHarnessMetrics, "begin", block_after_begin)
        try:
            controller = {"max_turns": 6, "continuation": {"max_continuations": 2}, "deadline": deadline.isoformat()}
            run_id, _ = await harness.engine.submit(
                "app-reader",
                {
                    "prompt": "verify",
                    "controller": controller,
                    "acceptance": {"required_checks": [{"kind": "content_contains", "value": "verified"}]},
                },
                ("domain_a",),
            )
            final = await _wait_terminal(harness.engine, run_id)
            assert blocked
            assert len(model.requests) == 1
            task = harness.durable.store.get_task_state(final.task_ref)
            assert task.extra["harness_model_calls"] == 1
            assert task.extra["harness_model_usage"]["total_tokens"] == 100
            assert len(task.extra["continuation"]["attempts"]) == 1
            assert await ledger.remaining() == 8092
            if blocker == "durable_cancel":
                assert final.status == "cancelled", final.error
                assert other.store.get(cancel_id).state is CommandState.APPLIED
            elif blocker == "deadline":
                assert final.status == "failed", final.error
                assert final.result["error_category"] == "controller_deadline"
            else:
                assert final.status == "failed", final.error
                assert final.result["content"] == "incomplete"
                assert final.result["acceptance"]["status"] == "acceptance_failed"
        finally:
            await harness.engine.close()
            harness.durable.store.dispose()
            other.store.dispose()
    finally:
        await model.stop()


async def test_deepagents_correction_survives_managed_approval_successor(deepagents_profile: Path) -> None:
    """A committed correction and approval action survive a real successor linkage."""
    profile_dir = write_profile(
        deepagents_profile.parent / "correction-approval-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / 'correction-approval.db'}",
            "workspace": "ws-a",
        },
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    write = ("submit_ticket", {"ticket": "T-1", "domain": "domain_a"})
    model = _ScriptedModelServer(
        "submit_ticket",
        write[1],
        "verified",
        request_calls=[[], [write], [write]],
        response_texts={0: "incomplete"},
        usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    )
    await model.start()
    first = second = None
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")
        first = _Harness(profile_dir, api)
        run_id, _ = await first.engine.submit(
            "app-reader",
            {
                "prompt": "verify",
                "controller": {"max_turns": 8, "continuation": {"max_continuations": 1}},
                "acceptance": {"required_checks": [{"kind": "content_contains", "value": "verified"}]},
            },
            ("domain_a",),
        )
        parked = await first.engine.wait_for(run_id)
        assert parked.status == "waiting_approval", parked.error
        task_ref = parked.task_ref
        old = first.durable.store.get_task_state(task_ref)
        assert len(old.extra["continuation"]["attempts"]) == 1
        assert api.calls == []
        receipt, reason = first.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            run_ref=first.durable.store.run_for_task(task_ref),
            wait_token=old.extra["wait"]["wait_token"],
            approval_ref="correction-approval",
        )
        assert reason is None and receipt.state.value == "applied", reason
        successor = first.durable.store.run_for_task(task_ref)
        assert successor.id != parked.run_ref.id
        second = _Harness(profile_dir, api)
        assert second.engine.resume(task_ref, successor, {}) is not None
        final = await _wait_terminal(second.engine, successor.id)
        assert final.status == "succeeded", final.error
        assert len(api.calls) == 1
        assert len(second.durable.store.get_task_state(task_ref).extra["continuation"]["attempts"]) == 1
        assert final.result["acceptance"]["status"] == "passed"
        from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

        persisted = attach_harness_run_record_store(second.durable.store).load_by_run_id_sync(successor.id)
        assert persisted is not None
        detail = persisted["detail"]
        assert detail["model_calls"] == len(model.requests) == 4
        assert detail["usage"] == {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48, "model_calls": 4}
    finally:
        for harness in (first, second):
            if harness is not None:
                await harness.engine.close()
                harness.durable.store.dispose()
        await model.stop()


async def test_deepagents_harness_sections_reach_model_preserve_priority_and_survive_restart(
    deepagents_profile: Path,
) -> None:
    """P1-2: declared harness.sections enter model context in priority order
    after trusted host instructions, stay bound in the durable config digest,
    and neither drop nor duplicate across restart/resume."""
    profile_dir = write_profile(
        deepagents_profile.parent / "harness-sections-profile",
        allowlist=["query_inventory", "submit_ticket"],
        durable={"database_url": f"sqlite:///{deepagents_profile.parent / 'harness-sections.db'}", "workspace": "ws-a"},
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
        deepagents={"system_prompt": "HOST_TRUSTED_SYSTEM_POLICY"},
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-HARNESS", "domain": "domain_a"},
        '{"summary": "done"}',
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        harness = _Harness(profile_dir, api)
        run_id, state = await harness.engine.submit(
            "app-reader",
            {
                "prompt": "USER_TASK_PROMPT_42",
                "output_schema": {"type": "object", "required": ["summary"]},
                "harness": {
                    "version": 1,
                    "sections": [
                        {"type": "instructions", "content": "HARNESS_INSTRUCTIONS_MARKER"},
                        {"type": "skills", "content": ["skill-alpha"]},
                        {"type": "memory", "content": {"fact": "memory-beta"}},
                    ],
                },
            },
            ("domain_a",),
        )
        assert state is not None
        parked = await harness.engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        assert len(model.requests) == 1

        first_messages = model.requests[0]["messages"]
        system_messages = [m["content"] for m in first_messages if m.get("role") == "system"]
        user_messages = [m["content"] for m in first_messages if m.get("role") == "user"]
        assert system_messages, first_messages
        sys_text = "\n".join(system_messages)
        # Host trusted system prompt leads, followed by instructions, skills, memory, output_schema.
        idx_host = sys_text.index("HOST_TRUSTED_SYSTEM_POLICY")
        idx_instr = sys_text.index("HARNESS_INSTRUCTIONS_MARKER")
        idx_skills = sys_text.index("skill-alpha")
        idx_memory = sys_text.index("memory-beta")
        idx_schema = sys_text.index("Return final output as JSON satisfying this schema:")
        assert idx_host < idx_instr < idx_skills < idx_memory < idx_schema
        # Ordinary task prompt stays strictly in user role, never promoted to system.
        assert "USER_TASK_PROMPT_42" not in sys_text
        assert user_messages == ["USER_TASK_PROMPT_42"]

        # Wake and resume on a fresh restarted engine: instructions survive without duplication.
        task_ref = parked.task_ref
        record = harness.durable.store.get_task_state(task_ref)
        wait = (record.extra or {}).get("wait") or {}
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=wait["wait_token"],
            approval_ref="approval-harness-1",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        await harness.engine.close()
        harness.durable.store.dispose()

        restarted = _Harness(profile_dir, api)
        assert restarted.engine.resume(task_ref, parked.run_ref, {}) is not None
        final = await _wait_terminal(restarted.engine, run_id)
        assert final.status == "succeeded", final.error
        assert len(model.requests) == 2

        second_messages = model.requests[1]["messages"]
        second_sys = "\n".join(m["content"] for m in second_messages if m.get("role") == "system")
        second_users = [m["content"] for m in second_messages if m.get("role") == "user"]
        assert second_sys.count("HOST_TRUSTED_SYSTEM_POLICY") == 1
        assert second_sys.count("HARNESS_INSTRUCTIONS_MARKER") == 1
        assert second_sys.count("skill-alpha") == 1
        assert second_sys.count("memory-beta") == 1
        assert second_users.count("USER_TASK_PROMPT_42") == 1
        await restarted.engine.close()
        restarted.durable.store.dispose()
    finally:
        await model.stop()


@pytest.mark.parametrize("trigger", ["deadline", "cancel"])
async def test_deepagents_mid_write_interruption_converges_to_reconciliation_required(
    deepagents_profile: Path, trigger: str
) -> None:
    """Review P1-1: if a deadline expires or user cancels while an external
    write is in flight, the task MUST converge to reconciliation_required
    (never failed/cancelled) and preserve the original action ledger identity."""
    from datetime import UTC, datetime, timedelta

    write_started = asyncio.Event()
    never_finish = asyncio.Event()

    class _BlockingWriteApi:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def __call__(self, tool_name: str, arguments: dict, principal: str, domains: list[str]) -> dict:
            self.calls.append({"tool": tool_name, "arguments": dict(arguments), "principal": principal})
            write_started.set()
            await never_finish.wait()
            return {"status": "ok", "result": "unreachable"}

    profile_dir = write_profile(
        deepagents_profile.parent / f"mid-write-{trigger}",
        allowlist=["query_inventory", "submit_inventory_update"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / f'mid-write-{trigger}.db'}",
            "workspace": "ws-a",
        },
        with_write_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BlockingWriteApi()
    model = _ScriptedModelServer(
        "submit_inventory_update",
        {"domain": "domain_a", "sku": "SKU-MIDWRITE", "quantity": 1},
        "should never finish",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        harness = _Harness(profile_dir, api)
        engine = harness.engine
        run_input: dict = {"prompt": "update inventory"}
        if trigger == "deadline":
            run_input["controller"] = {"deadline": (datetime.now(UTC) + timedelta(seconds=1.2)).isoformat()}
        run_id, state = await engine.submit("app-reader", run_input, ("domain_a",))
        assert state is not None
        await asyncio.wait_for(write_started.wait(), timeout=10.0)
        assert len(api.calls) == 1
        if trigger == "cancel":
            assert engine.request_cancel(run_id) is True

        final = None
        for _ in range(400):
            candidate = engine.get_state(run_id)
            if candidate is not None and candidate.status in {
                "succeeded",
                "failed",
                "unknown",
                "cancelled",
                "reconciliation_required",
            }:
                final = candidate
                break
            await asyncio.sleep(0.05)
        assert final is not None
        assert final.status == "reconciliation_required", (final.status, final.error)
        assert final.needs_reconciliation is True
        task_record = harness.durable.store.get_task_state(state.task_ref)
        assert task_record is not None
        assert task_record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED
        actions = harness.durable.store.list_run_actions(state.run_ref)
        assert len(actions) == 1
        assert actions[0]["pending_reconciliation"] is True
        assert actions[0]["execution_id"]
        await engine.close()
    finally:
        never_finish.set()
        await model.stop()
        harness.durable.store.dispose()


async def test_deepagents_approval_resume_releases_lease_on_park_and_waits_for_stale_lease(
    deepagents_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review P1-2: parking releases the dispatch lease before publishing
    waiting_approval, and even if a dead worker leaves an unexpired lease,
    the resumed worker waits for expiry and completes the approved action."""
    from hecate_durable.storage.lease import task_dispatch_lease_key
    from hecate_runner import engine as engine_module

    monkeypatch.setattr(engine_module, "_DISPATCH_LEASE_TTL_SECONDS", 0.6)
    profile_dir = write_profile(
        deepagents_profile.parent / "stale-lease-resume",
        allowlist=["query_inventory", "submit_ticket"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / 'stale-lease-resume.db'}",
            "workspace": "ws-a",
        },
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-STALE-LEASE", "domain": "domain_a"},
        "approved after stale lease expired",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        harness = _Harness(profile_dir, api)
        run_id, state = await harness.engine.submit("app-reader", {"prompt": "file ticket"}, ("domain_a",))
        assert state is not None
        parked = await harness.engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        assert api.calls == []

        task_ref = parked.task_ref
        lease_key = task_dispatch_lease_key(task_ref.issuer_domain, task_ref.id)
        # 1) Lease was already released before waiting_approval was published.
        stale = harness.durable.store.leases.acquire(lease_key, "simulated-dead-worker", 0.6)
        assert stale is not None, "dispatch lease must be released before waiting_approval is visible"

        # 2) Wake while the simulated dead worker still holds the unexpired lease.
        record = harness.durable.store.get_task_state(task_ref)
        wait = (record.extra or {}).get("wait") or {}
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=wait["wait_token"],
            approval_ref="approval-stale-lease",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        await harness.engine.close()
        harness.durable.store.dispose()

        restarted = _Harness(profile_dir, api)
        assert restarted.engine.resume(task_ref, parked.run_ref, {}) is not None
        final = await _wait_terminal(restarted.engine, run_id)
        assert final.status == "succeeded", final.error
        assert api.calls == [
            {
                "tool": "submit_ticket",
                "arguments": {"ticket": "T-STALE-LEASE", "domain": "domain_a"},
                "principal": "app-reader",
            }
        ]
        await restarted.engine.close()
        restarted.durable.store.dispose()
    finally:
        await model.stop()


async def test_deepagents_cancel_while_waiting_for_stale_lease_converges_and_blocks_restart_write(
    deepagents_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 review P1-2: cancelling while waiting for a stale lease persists
    the cancel command, converges to durable CANCELLED/APPLIED once the lease
    expires, and even if the waiting worker shuts down before lease expiry, a
    restarted runner consumes the durable cancel command with ZERO writes."""
    from hecate_durable.contracts.durable import CommandState
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_durable.storage.lease import task_dispatch_lease_key
    from hecate_runner import engine as engine_module

    monkeypatch.setattr(engine_module, "_DISPATCH_LEASE_TTL_SECONDS", 0.6)
    profile_dir = write_profile(
        deepagents_profile.parent / "cancel-stale-lease",
        allowlist=["query_inventory", "submit_ticket"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / 'cancel-stale-lease.db'}",
            "workspace": "ws-a",
        },
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-CANCEL-LEASE", "domain": "domain_a"},
        "should never finish",
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        # --- Case A: cancel while waiting for stale lease; same worker converges once lease expires. ---
        harness_a = _Harness(profile_dir, api)
        run_a_id, state_a = await harness_a.engine.submit("app-reader", {"prompt": "file ticket A"}, ("domain_a",))
        assert state_a is not None
        parked_a = await harness_a.engine.wait_for(run_a_id)
        assert parked_a.status == "waiting_approval"
        assert api.calls == []
        task_a = parked_a.task_ref
        lease_key_a = task_dispatch_lease_key(task_a.issuer_domain, task_a.id)
        assert harness_a.durable.store.leases.acquire(lease_key_a, "dead-worker-a", 0.6) is not None
        rec_a = harness_a.durable.store.get_task_state(task_a)
        receipt_a, reason_a = harness_a.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_a,
            wait_token=rec_a.extra["wait"]["wait_token"],
            approval_ref="approval-cancel-a",
            keep_run_linkage=True,
        )
        assert reason_a is None and receipt_a.state.value == "applied"
        await harness_a.engine.close()
        harness_a.durable.store.dispose()

        worker_a = _Harness(profile_dir, api)
        assert worker_a.engine.resume(task_a, parked_a.run_ref, {}) is not None
        for _ in range(100):
            if worker_a.engine.get_state(run_a_id) is not None:
                break
            await asyncio.sleep(0.01)
        cmd_a = f"cancel-wait-{uuid.uuid4()}"
        worker_a.durable.record_cancel(command_id=cmd_a, issuer="app-reader", task_ref=task_a, run_ref=parked_a.run_ref)
        assert worker_a.engine.request_cancel(run_a_id, command_id=cmd_a) is True
        final_a = await _wait_terminal(worker_a.engine, run_a_id)
        assert final_a.status == "cancelled", final_a.error
        assert api.calls == []
        assert len(model.requests) == 1
        assert worker_a.durable.store.get_task_state(task_a).lifecycle_state is TaskLifecycleState.CANCELLED
        assert worker_a.durable.store.get(cmd_a).state is CommandState.APPLIED
        rec_run_a = attach_harness_run_record_store(worker_a.durable.store).load_by_run_id_sync(run_a_id)
        assert rec_run_a is not None and rec_run_a["state"] == "cancelled"
        await worker_a.engine.close()
        worker_a.durable.store.dispose()

        # --- Case B: cancel while waiting, close worker BEFORE stale lease expires, then restart. ---
        model.requests.clear()
        harness_b = _Harness(profile_dir, api)
        run_b_id, state_b = await harness_b.engine.submit("app-reader", {"prompt": "file ticket B"}, ("domain_a",))
        assert state_b is not None
        parked_b = await harness_b.engine.wait_for(run_b_id)
        assert parked_b.status == "waiting_approval"
        task_b = parked_b.task_ref
        lease_key_b = task_dispatch_lease_key(task_b.issuer_domain, task_b.id)
        assert harness_b.durable.store.leases.acquire(lease_key_b, "dead-worker-b", 0.7) is not None
        rec_b = harness_b.durable.store.get_task_state(task_b)
        receipt_b, reason_b = harness_b.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_b,
            wait_token=rec_b.extra["wait"]["wait_token"],
            approval_ref="approval-cancel-b",
            keep_run_linkage=True,
        )
        assert reason_b is None and receipt_b.state.value == "applied"
        await harness_b.engine.close()
        harness_b.durable.store.dispose()

        worker_b = _Harness(profile_dir, api)
        assert worker_b.engine.resume(task_b, parked_b.run_ref, {}) is not None
        for _ in range(100):
            if worker_b.engine.get_state(run_b_id) is not None:
                break
            await asyncio.sleep(0.01)
        cmd_b = f"cancel-restart-{uuid.uuid4()}"
        worker_b.durable.record_cancel(command_id=cmd_b, issuer="app-reader", task_ref=task_b, run_ref=parked_b.run_ref)
        assert worker_b.engine.request_cancel(run_b_id, command_id=cmd_b) is True
        # Shut down Worker B BEFORE the 0.7s stale lease expires.
        await worker_b.engine.close()
        # Strict lease ownership: Worker B did NOT overwrite TaskStateRow while dead-worker-b held the lease.
        assert worker_b.durable.store.get_task_state(task_b).lifecycle_state is TaskLifecycleState.QUEUED
        assert worker_b.durable.store.get(cmd_b).state is CommandState.REQUESTED
        worker_b.durable.store.dispose()

        # Wait for the stale lease to expire, then restart a fresh Runner (Worker C).
        await asyncio.sleep(0.8)
        worker_c = _Harness(profile_dir, api)
        assert worker_c.engine.resume(task_b, parked_b.run_ref, {}) is not None
        final_b = await _wait_terminal(worker_c.engine, run_b_id)
        assert final_b.status == "cancelled", final_b.error
        # Business write count stays ZERO even after restart!
        assert api.calls == []
        assert len(model.requests) == 1
        assert worker_c.durable.store.get_task_state(task_b).lifecycle_state is TaskLifecycleState.CANCELLED
        assert worker_c.durable.store.get(cmd_b).state is CommandState.APPLIED
        rec_run_b = attach_harness_run_record_store(worker_c.durable.store).load_by_run_id_sync(run_b_id)
        assert rec_run_b is not None and rec_run_b["state"] == "cancelled"
        await worker_c.engine.close()
        worker_c.durable.store.dispose()
    finally:
        await model.stop()


async def test_deepagents_lease_wait_timeout_preserves_state_and_recovers_safely(
    deepagents_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 review: when a competing lease stays held past the wait window,
    the waiting worker refuses to overwrite durable task state (strict lease
    ownership), reports a diagnosable unavailable status, and a subsequent
    resume after explicit lease release recovers and completes the approved action once."""
    from hecate_durable.storage.lease import task_dispatch_lease_key
    from hecate_runner import engine as engine_module

    profile_dir = write_profile(
        deepagents_profile.parent / "lease-timeout-recover",
        allowlist=["query_inventory", "submit_ticket"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / 'lease-timeout-recover.db'}",
            "workspace": "ws-a",
        },
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-TIMEOUT-RECOVER", "domain": "domain_a"},
        "recovered after timeout",
    )
    await model.start()
    workers = []
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        harness = _Harness(profile_dir, api)
        workers.append(harness)
        run_id, state = await harness.engine.submit("app-reader", {"prompt": "file ticket"}, ("domain_a",))
        assert state is not None
        parked = await harness.engine.wait_for(run_id)
        assert parked.status == "waiting_approval"
        task_ref = parked.task_ref
        run_ref = parked.run_ref
        store = harness.durable.store
        record = store.get_task_state(task_ref)
        assert record is not None
        assert record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
        assert parked.wait_token and record.extra["wait"]["wait_token"] == parked.wait_token
        (execution_id,) = record.extra["harness_pending_actions"]
        assert api.calls == []
        assert store.list_run_actions(run_ref) == []

        await harness.engine.close()
        lease_key = task_dispatch_lease_key(task_ref.issuer_domain, task_ref.id)
        lease_ttl = engine_module._DISPATCH_LEASE_TTL_SECONDS
        competition = store.leases.acquire(lease_key, "competing-worker", lease_ttl)
        assert competition is not None
        receipt, reason = harness.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=parked.wait_token,
            approval_ref="approval-timeout-1",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        queued = store.get_task_state(task_ref)
        assert queued is not None
        assert queued.lifecycle_state is TaskLifecycleState.QUEUED

        # Shorten only the blocked attempt, while the competing lease remains live.
        with monkeypatch.context() as contention:
            contention.setattr(engine_module, "_DISPATCH_LEASE_TTL_SECONDS", 0.25)
            contention.setattr(engine_module, "_DISPATCH_LEASE_WAIT_GRACE_SECONDS", 0.0)
            blocked_worker = _Harness(profile_dir, api)
            workers.append(blocked_worker)
            assert blocked_worker.engine.resume(task_ref, run_ref, {}) is not None
            timed_out = await _wait_terminal(blocked_worker.engine, run_id)
        assert timed_out.status == "unknown"
        assert timed_out.result is not None
        assert timed_out.result["error_category"] == "dispatch_lease_unavailable"
        assert api.calls == []
        assert store.get_task_state(task_ref) == queued
        assert store.list_run_actions(run_ref) == []
        assert (
            store.leases.renew(lease_key, competition.holder, lease_ttl, fencing_token=competition.fencing_token)
            is not None
        )
        assert store.leases.release(lease_key, competition.holder, fencing_token=competition.fencing_token)

        worker = _Harness(profile_dir, api)
        workers.append(worker)
        assert worker.engine.resume(task_ref, run_ref, {}) is not None
        recovered = await _wait_terminal(worker.engine, run_id)
        assert recovered.status == "succeeded", recovered.error
        assert api.calls == [
            {
                "tool": "submit_ticket",
                "arguments": {"ticket": "T-TIMEOUT-RECOVER", "domain": "domain_a"},
                "principal": "app-reader",
            }
        ]
        assert worker.durable.store.get_task_state(task_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
        assert recovered.task_ref == task_ref
        assert recovered.run_ref == run_ref
        (action,) = store.list_run_actions(run_ref)
        assert action["execution_id"] == execution_id
        approval = store.read_local_approval(f"harness:{run_ref.issuer_domain}:{run_ref.id}:{execution_id}")
        assert approval is not None
        assert approval["judgment"] == "approved"
        assert approval["consumed_by"] == execution_id
        takeover_token = store.leases.current_token(lease_key)
        assert takeover_token is not None and takeover_token > competition.fencing_token
    finally:
        for worker in reversed(workers):
            await worker.engine.close()
            worker.durable.store.dispose()
        await model.stop()


async def test_deepagents_concurrent_worker_preserves_unconsumed_approval_wait_token(
    deepagents_profile: Path,
) -> None:
    """Round-3 review P1-1: a concurrent worker waiting on the dispatch lease
    must preserve an unconsumed approval wait and its original wait_token when
    the first worker parks and releases its lease."""
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    profile_dir = write_profile(
        deepagents_profile.parent / "concurrent-wait-token",
        allowlist=["query_inventory", "submit_ticket"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / 'concurrent-wait-token.db'}",
            "workspace": "ws-a",
        },
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-WAIT-TOKEN", "domain": "domain_a"},
        "approved with original token",
        gate_first_turn=release_first,
        first_turn_entered=first_entered,
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        worker_a = _Harness(profile_dir, api)
        worker_b = _Harness(profile_dir, api)
        run_id, state_a = await worker_a.engine.submit("app-reader", {"prompt": "file ticket"}, ("domain_a",))
        assert state_a is not None
        # Wait until Worker A holds the lease and is actively in model turn 1.
        await asyncio.wait_for(first_entered.wait(), timeout=10.0)
        task_ref = state_a.task_ref
        run_ref = state_a.run_ref

        # Worker B starts concurrently and blocks waiting for Worker A's lease.
        assert worker_b.engine.resume(task_ref, run_ref, {}) is not None
        await asyncio.sleep(0.1)

        # Release Worker A so it parks into waiting_approval and releases lease.
        release_first.set()
        parked_a = await worker_a.engine.wait_for(run_id)
        assert parked_a.status == "waiting_approval"
        original_token = parked_a.wait_token
        assert original_token

        # Worker B acquires the released lease and MUST exit without mutating the wait.
        settled_b = await worker_b.engine.wait_for(run_id)
        assert settled_b.status == "waiting_approval"
        assert settled_b.wait_token == original_token
        record = worker_a.durable.store.get_task_state(task_ref)
        assert record is not None
        assert record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
        assert (record.extra or {})["wait"]["wait_token"] == original_token
        assert len(model.requests) == 1
        assert api.calls == []

        # Approving with the ORIGINAL wait token succeeds (never wait token mismatch).
        receipt, reason = worker_a.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=original_token,
            approval_ref="approval-orig-token",
            keep_run_linkage=True,
        )
        assert reason is None and receipt.state.value == "applied"
        assert worker_a.engine.resume(task_ref, run_ref, {}) is not None
        final = await _wait_terminal(worker_a.engine, run_id)
        assert final.status == "succeeded", final.error
        assert api.calls == [
            {
                "tool": "submit_ticket",
                "arguments": {"ticket": "T-WAIT-TOKEN", "domain": "domain_a"},
                "principal": "app-reader",
            }
        ]
        await worker_a.engine.close()
        await worker_b.engine.close()
        worker_a.durable.store.dispose()
        worker_b.durable.store.dispose()
    finally:
        release_first.set()
        await model.stop()


async def test_deepagents_superseded_worker_exits_safely_without_disrupting_successor_run(
    deepagents_profile: Path,
) -> None:
    """Round-3 review P1-2: a stale worker for Run A that acquires the lease
    AFTER a wake established successor Run B must exit safely without mutating
    TaskStateRow or causing reconciliation_required, letting Run B succeed."""
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    allow_b_acquire = asyncio.Event()
    b_waiting = asyncio.Event()

    profile_dir = write_profile(
        deepagents_profile.parent / "superseded-worker-successor",
        allowlist=["query_inventory", "submit_ticket"],
        durable={
            "database_url": f"sqlite:///{deepagents_profile.parent / 'superseded-worker-successor.db'}",
            "workspace": "ws-a",
        },
        with_approval_tool=True,
        controller_loop=True,
        harness="deepagents",
    )
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "submit_ticket",
        {"ticket": "T-SUCCESSOR-SAFE", "domain": "domain_a"},
        "successor completed cleanly",
        gate_first_turn=release_first,
        first_turn_entered=first_entered,
    )
    await model.start()
    try:
        path = profile_dir / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        worker_a = _Harness(profile_dir, api)
        worker_b = _Harness(profile_dir, api)
        orig_b_acquire = worker_b.durable.store.leases.acquire

        def _gated_b_acquire(key: str, holder: str, ttl: float):
            b_waiting.set()
            if not allow_b_acquire.is_set():
                return None
            return orig_b_acquire(key, holder, ttl)

        worker_b.durable.store.leases.acquire = _gated_b_acquire

        run_a_id, state_a = await worker_a.engine.submit("app-reader", {"prompt": "file ticket"}, ("domain_a",))
        assert state_a is not None
        await asyncio.wait_for(first_entered.wait(), timeout=10.0)
        task_ref = state_a.task_ref
        run_a_ref = state_a.run_ref

        # Worker B starts for Run A while Worker A is running and waits for the lease.
        assert worker_b.engine.resume(task_ref, run_a_ref, {}) is not None
        await asyncio.wait_for(b_waiting.wait(), timeout=10.0)

        # Worker A parks into waiting_approval and releases its lease.
        release_first.set()
        parked_a = await worker_a.engine.wait_for(run_a_id)
        assert parked_a.status == "waiting_approval"

        # Approval wake creates successor Run B BEFORE Worker B acquires the lease.
        rec = worker_a.durable.store.get_task_state(task_ref)
        receipt, reason = worker_a.durable.apply_wake(
            command_id=f"wake-{uuid.uuid4()}",
            kind="resume",
            issuer="app-reader",
            task_ref=task_ref,
            wait_token=(rec.extra or {})["wait"]["wait_token"],
            approval_ref="approval-successor-safe",
            keep_run_linkage=False,
        )
        assert reason is None and receipt.state.value == "applied"
        run_b_ref = worker_a.durable.store.run_for_task(task_ref)
        assert run_b_ref is not None and run_b_ref != run_a_ref

        # Now let stale Worker B (Run A) acquire the lease: it must see Run B
        # owns the task and exit cleanly without touching TaskStateRow.
        allow_b_acquire.set()
        stale_b = await _wait_terminal(worker_b.engine, run_a_id)
        assert stale_b.status == "unknown"
        assert stale_b.result is not None
        assert stale_b.result["error_category"] == "run_superseded"
        assert api.calls == []
        state_after_b = worker_a.durable.store.get_task_state(task_ref)
        assert state_after_b is not None
        assert state_after_b.lifecycle_state is TaskLifecycleState.QUEUED

        # Worker C drives successor Run B to completion cleanly.
        worker_c = _Harness(profile_dir, api)
        assert worker_c.engine.resume(task_ref, run_b_ref, {}) is not None
        final_c = await _wait_terminal(worker_c.engine, run_b_ref.id)
        assert final_c.status == "succeeded", final_c.error
        assert api.calls == [
            {
                "tool": "submit_ticket",
                "arguments": {"ticket": "T-SUCCESSOR-SAFE", "domain": "domain_a"},
                "principal": "app-reader",
            }
        ]
        assert worker_c.durable.store.get_task_state(task_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
        await worker_a.engine.close()
        await worker_b.engine.close()
        await worker_c.engine.close()
        worker_a.durable.store.dispose()
        worker_b.durable.store.dispose()
        worker_c.durable.store.dispose()
    finally:
        release_first.set()
        allow_b_acquire.set()
        await model.stop()


async def test_deepagents_competing_worker_completion_rejects_pending_cancel_command(
    deepagents_profile: Path,
) -> None:
    """Round-3 review P2: when a waiting worker accepts a cancel request but
    the active worker succeeds first, both workers converge to succeeded AND
    the pending cancel command transitions to REJECTED (never stuck REQUESTED)."""
    from hecate_durable.contracts.durable import CommandState

    second_entered = asyncio.Event()
    release_second = asyncio.Event()
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "SKU-COMPETE"},
        "worker A finished first",
        gate_second_turn=release_second,
        second_turn_entered=second_entered,
    )
    await model.start()
    try:
        path = deepagents_profile / "runner.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["model"] = {"backend": "endpoint", "endpoint": model.url}
        path.write_text(json.dumps(config), encoding="utf-8")

        worker_a = _Harness(deepagents_profile, api)
        worker_b = _Harness(deepagents_profile, api)
        run_id, state_a = await worker_a.engine.submit("app-reader", {"prompt": "check stock"}, ("domain_a",))
        assert state_a is not None
        await asyncio.wait_for(second_entered.wait(), timeout=10.0)
        task_ref = state_a.task_ref
        run_ref = state_a.run_ref

        # Worker B waits for Worker A's lease and accepts a cancel command.
        assert worker_b.engine.resume(task_ref, run_ref, {}) is not None
        cmd_id = f"cancel-compete-{uuid.uuid4()}"
        worker_b.durable.record_cancel(command_id=cmd_id, issuer="app-reader", task_ref=task_ref, run_ref=run_ref)
        assert worker_b.engine.request_cancel(run_id, command_id=cmd_id) is True

        # Worker A finishes first and commits SUCCEEDED.
        release_second.set()
        final_a = await _wait_terminal(worker_a.engine, run_id)
        final_b = await _wait_terminal(worker_b.engine, run_id)
        assert final_a.status == "succeeded", final_a.error
        assert final_b.status == "succeeded", final_b.error
        assert worker_a.durable.store.get_task_state(task_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
        cancel_receipt = worker_a.durable.store.get(cmd_id)
        assert cancel_receipt is not None
        assert cancel_receipt.state is CommandState.REJECTED
        await worker_a.engine.close()
        await worker_b.engine.close()
        worker_a.durable.store.dispose()
        worker_b.durable.store.dispose()
    finally:
        release_second.set()
        await model.stop()


async def test_isolated_runner_timeout_cancels_model_without_dispatch(deepagents_profile) -> None:
    image = _test_worker_image()
    started, blocked = asyncio.Event(), asyncio.Event()
    api = _BusinessApi()
    model = _ScriptedModelServer(
        "query_inventory",
        {"domain": "domain_a", "sku": "timeout"},
        "should not run",
        first_turn_entered=started,
        gate_first_turn=blocked,
    )
    await model.start()
    path = deepagents_profile / "runner.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["model"] = {"backend": "endpoint", "endpoint": model.url}
    config["deepagents"] = {"isolated_worker_image": image, "timeout_seconds": 4}
    path.write_text(json.dumps(config), encoding="utf-8")
    harness = _Harness(deepagents_profile, api)
    try:
        run, _ = await harness.engine.submit("app-reader", {"input": {"prompt": "check stock"}}, ("domain_a",))
        final = await asyncio.wait_for(harness.engine.wait_for(run), timeout=25)
        assert started.is_set()
        assert final.status == "failed", final.error
        assert "timed out" in (final.error or "")
        assert api.calls == []
    finally:
        blocked.set()
        await harness.engine.close()
        await model.stop()
        harness.durable.store.dispose()
