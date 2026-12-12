"""Deep Agents harness adapter for Hecate.

This package adapts the Deep Agents SDK (LangChain/LangGraph harness) to the
Hecate runtime kernel contracts. Model calls route through a host-injected
managed model port, tools execute through host-provided controlled executors,
and reasoning events convert into plain platform-agnostic dicts.

The package depends only on ``hecate-runtime`` contracts and the Deep Agents
SDK; the platform (``hecate``) and the managed runner consume it from above.
"""

from hecate_deepagents.adapter import (
    CANCELLED,
    FAILED,
    SUCCEEDED,
    CancelRequestedError,
    CompactionOptions,
    DeepAgentsAdapter,
    ExecutionLimits,
    ModelCallLimitError,
    RunHandle,
    RunResult,
)
from hecate_deepagents.events import RunEventCollector
from hecate_deepagents.messages import MessageConversionError
from hecate_deepagents.model import HecateManagedChatModel, ManagedModelError, ManagedModelStream
from hecate_deepagents.tools import (
    ToolArgumentError,
    ToolBridge,
    ToolDefinition,
    ToolExecutor,
    ToolNotAuthorizedError,
)

__version__ = "0.1.0"

__all__ = [
    "CANCELLED",
    "FAILED",
    "SUCCEEDED",
    "CancelRequestedError",
    "CompactionOptions",
    "DeepAgentsAdapter",
    "ExecutionLimits",
    "HecateManagedChatModel",
    "ManagedModelError",
    "ManagedModelStream",
    "MessageConversionError",
    "ModelCallLimitError",
    "RunEventCollector",
    "RunHandle",
    "RunResult",
    "ToolArgumentError",
    "ToolBridge",
    "ToolDefinition",
    "ToolExecutor",
    "ToolNotAuthorizedError",
    "__version__",
]
