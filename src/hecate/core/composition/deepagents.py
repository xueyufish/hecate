"""Composition entry binding the Deep Agents backend to host capabilities.

The platform adapter resolves the execution definition — the managed model
callback from the shared ``RuntimePort``, the authorized tool bridge, the
system instructions, and execution limits — BEFORE submission, exactly like
the builtin backend's ``builtin`` namespace. This module assembles that
``deepagents`` namespace from explicit host capabilities so integration tests
(and the M2-T1c production entry migration) can drive the harness through the
existing ``AgentExecutionBackend`` contract without touching ORM.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from hecate_runtime.ports import RuntimePort

from hecate.core.composition.runtime_port_adapter import _invoke_params
from hecate.execution.deepagents_backend import DeepAgentsExecutionBackend

if TYPE_CHECKING:
    from hecate_deepagents import CompactionOptions, ExecutionLimits, ToolBridge


def create_deepagents_backend(*, issuer_domain: str = "hecate-deepagents") -> DeepAgentsExecutionBackend:
    """Create the Deep Agents execution backend (no shared assembly wired)."""
    return DeepAgentsExecutionBackend(issuer_domain=issuer_domain)


def assemble_deepagents_config(
    port: RuntimePort,
    *,
    model_config: Mapping[str, Any],
    tool_bridge: ToolBridge | None = None,
    system_prompt: str = "You are a helpful assistant.",
    limits: ExecutionLimits | None = None,
    thread_files: bool = False,
    compaction: CompactionOptions | None = None,
) -> dict[str, Any]:
    """Build the ``backend_config_ns['deepagents']`` payload for one submission.

    ``port`` is any ``RuntimePort``-shaped object; its
    ``llm_invoke_structured`` becomes the managed model stream, with the
    host-selected model and the production port's supported invoke parameters.

    Args:
        port: RuntimePort-shaped host port (production adapter or stub).
        model_config: Host-resolved model identifier and request settings.
        tool_bridge: Optional authorized tool bridge (definitions + executor).
        system_prompt: Host-authored instructions for the harness.
        limits: Optional adapter ``ExecutionLimits``.
        thread_files: Expose file tools scoped to the run's graph state.
        compaction: Optional adapter ``CompactionOptions``.

    Returns:
        The config namespace dict consumed by ``DeepAgentsExecutionBackend``.
    """
    resolved_model = dict(model_config)
    model = resolved_model.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model_config must include the host-authorized model identifier")

    return {
        "managed_stream": port.llm_invoke_structured,
        "model_config": {"model": model, **_invoke_params(resolved_model)},
        "tool_bridge": tool_bridge,
        "system_prompt": system_prompt,
        "limits": limits,
        "thread_files": thread_files,
        "compaction": compaction,
    }
