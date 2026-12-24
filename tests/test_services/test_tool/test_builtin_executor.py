"""Tests for BuiltInToolExecutor — each tool with mock filesystem and sandbox."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS, BuiltInToolExecutor
from hecate.tools.tool.search import SearchProvider


class MockSearchProvider(SearchProvider):
    """Mock search provider for testing."""

    async def search(self, query: str, max_results: int = 5) -> list[dict]:
        return [
            {"title": f"Result for {query}", "url": "https://example.com", "snippet": "test snippet"},
        ]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path / "workspace"


@pytest.fixture
def executor(workspace: Path) -> BuiltInToolExecutor:
    return BuiltInToolExecutor(
        search_provider=MockSearchProvider(),
        workspace_root=str(workspace),
    )


class TestWebSearch:
    async def test_basic_search(self, executor: BuiltInToolExecutor) -> None:
        result = await executor.execute("web_search", {"query": "test query"})
        assert len(result) == 1
        assert result[0]["title"] == "Result for test query"
        assert result[0]["url"] == "https://example.com"

    async def test_search_with_max_results(self, executor: BuiltInToolExecutor) -> None:
        result = await executor.execute("web_search", {"query": "test", "max_results": 3})
        assert isinstance(result, list)


class TestReadFile:
    async def test_read_existing_file(self, executor: BuiltInToolExecutor, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "test.txt").write_text("hello world")
        result = await executor.execute("read_file", {"path": "test.txt"})
        assert result == "hello world"

    async def test_read_nonexistent_raises(self, executor: BuiltInToolExecutor) -> None:
        with pytest.raises(FileNotFoundError):
            await executor.execute("read_file", {"path": "nonexistent.txt"})

    async def test_path_traversal_blocked(self, executor: BuiltInToolExecutor) -> None:
        with pytest.raises(ValueError, match="Path traversal"):
            await executor.execute("read_file", {"path": "../../etc/passwd"})


class TestWriteFile:
    async def test_write_new_file(self, executor: BuiltInToolExecutor, workspace: Path) -> None:
        result = await executor.execute("write_file", {"path": "output.txt", "content": "data"})
        assert "Written" in result
        assert (workspace / "output.txt").read_text() == "data"

    async def test_write_creates_parent_dirs(self, executor: BuiltInToolExecutor, workspace: Path) -> None:
        await executor.execute("write_file", {"path": "a/b/c.txt", "content": "nested"})
        assert (workspace / "a" / "b" / "c.txt").read_text() == "nested"

    async def test_write_absolute_path_blocked(self, executor: BuiltInToolExecutor) -> None:
        with pytest.raises(ValueError, match="Path traversal"):
            await executor.execute("write_file", {"path": "/etc/passwd", "content": "bad"})


class TestListFiles:
    async def test_list_root(self, executor: BuiltInToolExecutor, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "a.txt").touch()
        (workspace / "b.txt").touch()
        result = await executor.execute("list_files", {})
        assert sorted(result) == ["a.txt", "b.txt"]

    async def test_list_subdirectory(self, executor: BuiltInToolExecutor, workspace: Path) -> None:
        (workspace / "data").mkdir(parents=True)
        (workspace / "data" / "file.txt").touch()
        result = await executor.execute("list_files", {"path": "data"})
        assert result == ["file.txt"]

    async def test_list_nonexistent_raises(self, executor: BuiltInToolExecutor) -> None:
        with pytest.raises(FileNotFoundError):
            await executor.execute("list_files", {"path": "nonexistent"})


class TestExecuteCode:
    @pytest.mark.parametrize("network_policy,module", [("deny_all", "controlled"), ("allow_all", "executor")])
    async def test_sandbox_unavailable(
        self, executor: BuiltInToolExecutor, monkeypatch: pytest.MonkeyPatch, network_policy: str, module: str
    ) -> None:
        monkeypatch.setattr("hecate.core.config.settings.AGENT_ENV_NETWORK_POLICY", network_policy)
        monkeypatch.setattr("hecate.core.config.settings.AGENT_ENV_SANDBOX_ENFORCEMENT", False)
        with patch.dict("sys.modules", {f"hecate_sandbox.sandbox.{module}": None}):
            result = await executor.execute("execute_code", {"code": "print(1)"})
        assert result["exit_code"] == -1
        assert "unavailable" in result["stderr"].lower()

    @pytest.mark.parametrize("failure", ["docker_missing", "create_failed"])
    async def test_controlled_sandbox_unavailable(
        self, executor: BuiltInToolExecutor, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        from hecate_sandbox.sandbox import controlled

        commands = []

        async def docker(command, *arguments, **kwargs):
            commands.append(command)
            if failure == "docker_missing":
                raise FileNotFoundError("docker")
            return (1 if command == "create" else 0), b"", b""

        monkeypatch.setattr("hecate.core.config.settings.AGENT_ENV_NETWORK_POLICY", "deny_all")
        monkeypatch.setattr(controlled, "_docker", docker)
        result = await executor.execute("execute_code", {"code": "print(1)"})

        assert result == {
            "stdout": "",
            "stderr": "Sandbox unavailable: Docker is not configured",
            "exit_code": -1,
            "timed_out": False,
        }
        assert commands == (["create"] if failure == "docker_missing" else ["create", "rm"])

    async def test_unknown_sandbox_outcome_propagates(
        self, executor: BuiltInToolExecutor, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hecate_sandbox.sandbox import controlled

        async def execute(source):
            raise RuntimeError("controlled sandbox process outcome is unknown")

        monkeypatch.setattr(controlled, "execute_controlled_python", execute)
        with pytest.raises(RuntimeError, match="outcome is unknown"):
            await executor.execute_sandbox({"code": "print(1)"})


class TestUnknownTool:
    async def test_unknown_tool_raises(self, executor: BuiltInToolExecutor) -> None:
        with pytest.raises(ValueError, match="Unknown built-in tool"):
            await executor.execute("nonexistent", {})


class TestToolDefinitions:
    def test_all_21_tools_defined(self) -> None:
        expected = {
            "web_search",
            "load_skill",
            "read_file",
            "write_file",
            "list_files",
            "execute_code",
            "browser_navigate",
            "browser_click",
            "browser_type",
            "browser_extract",
            "browser_screenshot",
            "browser_fill_form",
            "recall",
            # agent-memory-tools
            "memory_replace",
            "memory_insert",
            "memory_rethink",
            "memory_search",
            "memory_add",
            "memory_update",
            "memory_forget",
            "conversation_search",
            # 4.21 reflection tools — gated on REFLECTION_ENABLED at
            # seeding time (see get_visible_memory_tool_names); this
            # test asserts the static definitions are present, the
            # runtime seeding check is in test_memory_tools.py.
            "reflection_search",
            "work_context_query",
        }
        assert set(BUILTIN_TOOL_DEFINITIONS.keys()) == expected

    def test_each_definition_has_required_keys(self) -> None:
        for name, defn in BUILTIN_TOOL_DEFINITIONS.items():
            assert "description" in defn, f"{name} missing description"
            assert "parameters" in defn, f"{name} missing parameters"
            assert "type" in defn["parameters"], f"{name} parameters missing type"
            assert "risk_level" in defn, f"{name} missing risk_level"

    def test_browser_tools_default_to_medium_risk(self) -> None:
        for name in (
            "browser_navigate",
            "browser_click",
            "browser_type",
            "browser_extract",
            "browser_screenshot",
            "browser_fill_form",
        ):
            assert BUILTIN_TOOL_DEFINITIONS[name]["risk_level"] == "MEDIUM"
