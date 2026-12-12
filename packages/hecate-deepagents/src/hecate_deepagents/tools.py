"""Controlled tool bridge between host-authorized tools and Deep Agents.

The host (platform or managed runner) supplies explicit tool definitions plus
one asynchronous executor callback. The bridge wraps each definition as a
LangChain tool so the Deep Agents harness can propose calls, while execution
always routes through the host executor: arguments are validated against the
declared JSON schema, unregistered names are rejected outright, and tool
errors surface as failed tool results instead of crashing the reasoning loop.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any

import jsonschema
from langchain_core.tools import BaseTool
from referencing import Registry


class ToolNotAuthorizedError(LookupError):
    """The model proposed a tool the host never authorized."""

    def __init__(self, name: str) -> None:
        super().__init__(f"tool {name!r} is not authorized for this run")
        self.name = name


class ToolArgumentError(ValueError):
    """Tool arguments failed the declared JSON schema."""

    def __init__(self, name: str, message: str) -> None:
        super().__init__(f"invalid arguments for tool {name!r}: {message}")
        self.name = name


@dataclass(frozen=True)
class ToolDefinition:
    """Host-authorized tool definition (name, description, JSON schema)."""

    name: str
    description: str
    parameters: dict[str, Any]

    def to_openai_schema(self) -> dict[str, Any]:
        """OpenAI function-tool schema passed to the managed model call."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": deepcopy(self.parameters),
            },
        }


ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[Any]]
"""Async ``(name, arguments) -> result`` callback provided by the host."""


class ControlledTool(BaseTool):
    """LangChain tool whose execution is delegated to the host executor."""

    definition: ToolDefinition
    executor: ToolExecutor
    args_schema: dict[str, Any]

    def __init__(self, definition: ToolDefinition, executor: ToolExecutor) -> None:
        super().__init__(
            name=definition.name,
            description=definition.description,
            args_schema=deepcopy(definition.parameters),
            definition=definition,
            executor=executor,
        )

    def _run(self, **kwargs: Any) -> Any:
        raise NotImplementedError("ControlledTool only supports async execution")

    async def _arun(self, **kwargs: Any) -> Any:
        return await invoke_controlled_tool(self.definition, self.executor, kwargs)


class ToolBridge:
    """Wrap host-authorized tool definitions for the Deep Agents harness."""

    def __init__(
        self,
        definitions: list[ToolDefinition],
        executor: ToolExecutor,
        *,
        allowed_names: frozenset[str] | None = None,
    ) -> None:
        seen: dict[str, ToolDefinition] = {}
        for definition in definitions:
            if definition.name in seen:
                raise ValueError(f"duplicate tool definition {definition.name!r}")
            seen[definition.name] = definition
        self._allowed = frozenset(seen) if allowed_names is None else frozenset(allowed_names)
        if unknown := self._allowed.difference(seen):
            raise ValueError(f"allowlist includes undefined tools: {sorted(unknown)}")
        self._definitions = {
            name: replace(definition, parameters=deepcopy(definition.parameters))
            for name, definition in seen.items()
            if name in self._allowed
        }
        self._executor = executor

    @property
    def definitions(self) -> dict[str, ToolDefinition]:
        """Authorized tool definitions keyed by name."""
        return deepcopy(self._definitions)

    @property
    def allowed_names(self) -> frozenset[str]:
        """Tool names the model may call."""
        return self._allowed

    def langchain_tools(self, *, before_execute: Callable[[], None] | None = None) -> list[BaseTool]:
        """LangChain tool instances exposed to the Deep Agents harness."""

        async def execute(name: str, arguments: dict[str, Any]) -> Any:
            if before_execute is not None:
                before_execute()
            return await self._executor(name, arguments)

        return [ControlledTool(definition, execute) for definition in self.definitions.values()]

    def model_tool_schemas(self) -> list[dict[str, Any]]:
        """OpenAI tool schemas for the managed model call ``config['tools']``."""
        return [definition.to_openai_schema() for definition in self._definitions.values()]

    def reject_unregistered(self, name: str) -> None:
        """Raise unless ``name`` is an authorized tool."""
        if name not in self._allowed:
            raise ToolNotAuthorizedError(name)


async def invoke_controlled_tool(
    definition: ToolDefinition,
    executor: ToolExecutor,
    arguments: dict[str, Any],
) -> Any:
    """Validate arguments and execute one host-authorized tool.

    Schema validation happens before the executor is touched, so an invalid
    call never reaches host code. The executor's return value is serialized
    to a JSON string (plain dicts round-trip verbatim; anything else is
    stringified) to keep the tool result a stable text payload.
    """
    _validate_arguments(definition, arguments)
    result = await executor(definition.name, arguments)
    return _serialize_result(result)


def _validate_arguments(definition: ToolDefinition, arguments: dict[str, Any]) -> None:
    # Declared properties are the entire accepted argument surface: undeclared
    # keys are rejected fail-closed so a hallucinated parameter never reaches
    # host code unless the host schema explicitly allows them.
    schema = dict(definition.parameters)
    schema.setdefault("additionalProperties", False)
    try:
        jsonschema.validate(instance=arguments, schema=schema, registry=Registry())
    except jsonschema.ValidationError as error:
        raise ToolArgumentError(definition.name, error.message) from error


def _serialize_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=repr)
    except (TypeError, ValueError):
        return repr(result)
