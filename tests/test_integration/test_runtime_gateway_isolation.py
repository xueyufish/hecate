"""Exercise the normal Runner worker through a real controlled Skill and Gateway."""

from __future__ import annotations

import asyncio
import json
import os
from importlib import import_module

import pytest
from hecate_durable.storage import SqlDurableStore
from hecate_runner.durable import DurableRuntime
from hecate_runner.engine import ExecutionEngine
from hecate_runner.evidence import EvidenceStore
from hecate_runner.profile import load_profile

from tests.test_tools.test_gateway.test_connector import _exercise_runtime_reference


async def test_runner_isolated_worker_reaches_approved_skill_gateway(db_session, tmp_path, monkeypatch):
    """One durable Runner submission reaches the approved Skill's reference HTTP endpoint once."""
    monkeypatch.setenv("RUNNER_SHUTDOWN_TOKEN", "synthetic-integration-shutdown")
    image = os.environ.get("HECATE_TEST_ISOLATED_RUNNER_IMAGE")
    if not image:
        pytest.skip("build and select the isolated Runner worker image")
    write_profile = import_module("packages.hecate-runner.tests.conftest_runner").write_profile

    async def dispatch_skill(port, skill, arguments):
        model_views = []
        skill_results = []

        async def model(reader, writer):
            try:
                raw = (await reader.readuntil(b"\r\n\r\n")).decode("iso-8859-1")
                size = next(
                    int(line.split(":", 1)[1])
                    for line in raw.splitlines()
                    if line.lower().startswith("content-length:")
                )
                messages = json.loads(await reader.readexactly(size))["messages"]
                model_views.append(messages)
                if any(message["role"] == "tool" for message in messages):
                    result = {"content": "approved skill completed"}
                else:
                    result = {
                        "tool_calls": [
                            {
                                "id": "runner-skill",
                                "type": "function",
                                "function": {
                                    "name": "query_inventory",
                                    "arguments": json.dumps({"domain": "domain_a", "sku": "APPROVED"}),
                                },
                            }
                        ]
                    }
                body = json.dumps(result).encode()
                headers = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
                writer.write(headers.encode() + body)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def approved_outlet(name, tool_arguments, principal, domains):
            assert name == "query_inventory"
            assert tool_arguments == {"domain": "domain_a", "sku": "APPROVED"}
            assert principal == "app-reader" and domains == ["domain_a"]
            result = await port.tool_execute_sandbox(
                "execute_skill_script",
                arguments,
                {"_approved_skill_bundle": skill, "invocation_id": "runner-approved-skill"},
            )
            skill_results.append(result)
            return {"status": "ok", "result": result["stdout"]}

        database_url = f"sqlite:///{tmp_path / 'runner-gateway.db'}"
        profile_dir = write_profile(
            tmp_path / "runner-gateway",
            durable={"database_url": database_url, "workspace": "ws-a"},
            controller_loop=True,
            harness="deepagents",
            deepagents={"isolated_worker_image": image},
        )
        model_server = await asyncio.start_server(model, "127.0.0.1", 0)
        async with model_server:
            model_port = model_server.sockets[0].getsockname()[1]
            config_path = profile_dir / "runner.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["model"] = {"backend": "endpoint", "endpoint": f"http://127.0.0.1:{model_port}/invoke"}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            profile = load_profile(profile_dir)
            store = SqlDurableStore(database_url)
            store.create_schema()
            durable = DurableRuntime(store, workspace="ws-a")
            engine = ExecutionEngine(
                profile, EvidenceStore(profile.config.evidence_dir), approved_outlet, durable=durable
            )
            try:
                run_id, _ = await engine.submit(
                    "app-reader", {"input": {"prompt": "run the approved lookup"}}, ("domain_a",)
                )
                final = await engine.wait_for(run_id, timeout=30)
                assert final.status == "succeeded", final.error
                assert len(skill_results) == 1
                assert skill_results[0]["exit_code"] == 0, skill_results[0]["stderr"]
                assert skill_results[0]["stdout"] == "verified: isolated Skill reached its Gateway capability\n"
                assert any("isolated Skill reached its Gateway capability" in str(view) for view in model_views)
                assert all("source_data" not in str(view) for view in model_views)
            finally:
                await engine.close()
                store.dispose()

    await _exercise_runtime_reference(db_session, tmp_path, monkeypatch, isolated=True, runner_skill=dispatch_skill)
