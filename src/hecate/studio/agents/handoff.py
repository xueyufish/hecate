"""Handoff tool provider for multi-agent orchestration.

Generates the ``handoff_to_agent`` tool schema and injects it into agent
tool lists based on handoff edges in the compiled graph. When the LLM
calls this tool, the execution returns a Command(goto=target) to transfer
control to the target agent node.

Supports three context-passing strategies for the downstream agent:
- ``inherited`` (default): full message history passed through.
- ``isolated``: fresh context with only the triggering message.
- ``summarized``: collapsed summary of prior history.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def build_handoff_tool_schema(
    target_node_ids: list[str],
    descriptions_by_target: dict[str, str] | None = None,
    source_description: str | None = None,
) -> dict[str, Any]:
    """Build the JSON schema for the handoff_to_agent tool.

    The tool accepts a ``target`` parameter specifying which agent to
    hand off control to. Only node IDs that are connected via handoff
    edges are valid targets.

    When ``descriptions_by_target`` is provided, the tool description
    includes each target's role for accurate LLM routing. When absent,
    falls back to a generic description.

    Args:
        target_node_ids: List of valid target agent node IDs.
        descriptions_by_target: Optional dict mapping target node ID to
            its role description. Used to build per-target descriptions.
        source_description: Optional override for the overall tool description.
            When set, replaces the auto-generated description entirely.

    Returns:
        Tool schema dict suitable for inclusion in an LLM tool list.
    """
    if source_description:
        tool_description = source_description
    elif descriptions_by_target:
        lines = ["Transfer to a specialist agent. Available targets:"]
        for target_id in target_node_ids:
            desc = descriptions_by_target.get(target_id, target_id)
            lines.append(f"- {target_id}: {desc}")
        tool_description = "\n".join(lines)
    else:
        tool_description = (
            "Transfer control to another agent. Use this when the user's "
            "request is better handled by a specialist agent. "
            f"Available targets: {', '.join(target_node_ids)}"
        )

    return {
        "type": "function",
        "function": {
            "name": "handoff_to_agent",
            "description": tool_description,
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": target_node_ids,
                        "description": "The agent node ID to transfer control to",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Brief explanation of why this handoff is needed",
                    },
                },
                "required": ["target"],
            },
        },
    }


def inject_handoff_tools_from_targets(
    tools: list[dict[str, Any]],
    handoff_targets: list[dict[str, str]],
    source_description: str | None = None,
) -> list[dict[str, Any]]:
    """Inject the handoff tool using a pre-built target list.

    Unlike ``inject_handoff_tools``, this function does not require a
    CompiledGraph. It accepts a list of ``{"node_id": str, "description": str}``
    dicts as populated by ``PregelRuntime._build_handoff_targets``.

    Args:
        tools: The agent's current tool list.
        handoff_targets: List of target dicts from execution_context.
        source_description: Optional override for the tool description.

    Returns:
        Updated tool list with handoff tool appended.
    """
    if not handoff_targets:
        return tools
    target_ids = [t["node_id"] for t in handoff_targets]
    descriptions = {t["node_id"]: t.get("description", t["node_id"]) for t in handoff_targets}
    handoff_tool = build_handoff_tool_schema(
        target_ids,
        descriptions_by_target=descriptions,
        source_description=source_description,
    )
    return list(tools) + [handoff_tool]


def validate_handoff_target_from_list(
    handoff_targets: list[dict[str, str]],
    target: str,
) -> str:
    """Validate that a handoff target is in the allowed target list.

    Args:
        handoff_targets: List of target dicts from execution_context.
        target: The proposed target node ID.

    Returns:
        The validated target string.

    Raises:
        ValueError: If the target is not a valid handoff destination.
    """
    allowed = {t["node_id"] for t in handoff_targets}
    if target not in allowed:
        raise ValueError(
            f"Invalid handoff target '{target}'. Allowed targets: {', '.join(sorted(allowed)) or '(none)'}"
        )
    return target


def is_handoff_tool_call(tool_name: str) -> bool:
    """Check if a tool call name is the handoff tool.

    Args:
        tool_name: The tool name from the LLM's tool call.

    Returns:
        True if this is the handoff tool.
    """
    return tool_name == "handoff_to_agent"
