"""Deep Agents harness adapter for Hecate.

This package adapts the Deep Agents SDK (LangChain/LangGraph harness) to the
Hecate runtime kernel contracts. Model calls route through a host-injected
managed model port, tools execute through host-provided controlled executors,
and reasoning events convert into plain platform-agnostic dicts.

The package depends only on ``hecate-runtime`` contracts and the Deep Agents
SDK; the platform (``hecate``) and the managed runner consume it from above.
"""

from hecate_runtime.harness_checkpoint import (
    HarnessCheckpointCorruptError,
    HarnessCheckpointRecord,
    HarnessCheckpointStore,
    HarnessCheckpointUnavailableError,
    StaleHarnessCheckpointWriteError,
)

from hecate_deepagents.adapter import (
    CANCELLED,
    FAILED,
    PAUSED,
    STOPPED,
    SUCCEEDED,
    CancelRequestedError,
    CompactionOptions,
    DeepAgentsAdapter,
    ExecutionLimits,
    ModelCallLimitError,
    RunHandle,
    RunResult,
)
from hecate_deepagents.checkpoint import (
    CheckpointBindingConflictError,
    CheckpointCorruptError,
    CheckpointStoreUnavailableError,
    HecateCheckpointSaver,
    StaleCheckpointWriteError,
)
from hecate_deepagents.events import RunEventCollector
from hecate_deepagents.messages import MessageConversionError
from hecate_deepagents.model import HecateManagedChatModel, ManagedModelError, ManagedModelStream
from hecate_deepagents.offload import (
    LargeResultOffloader,
    OffloadAccessDeniedError,
    OffloadContext,
    OffloadIntegrityError,
    OffloadStore,
    OffloadUnavailableError,
)
from hecate_deepagents.recovery import (
    ADAPTER_VERSION,
    CHECKPOINT_FORMAT_VERSION,
    HARNESS_TYPE,
    BindingConflictError,
    HarnessBinding,
    canonical_config_digest,
    persistable_config_facts,
    validate_binding,
)
from hecate_deepagents.tools import (
    ActionExecutionRef,
    ControlledActionResult,
    ExecutionLeaseLostError,
    GovernedActionGateway,
    GovernedToolMiddleware,
    HarnessPauseRequested,
    OutcomeUnknownBlockError,
    ToolArgumentError,
    ToolBridge,
    ToolDefinition,
    ToolExecutor,
    ToolNotAuthorizedError,
    ToolProposal,
)

__version__ = "0.2.0"

__all__ = [
    "ADAPTER_VERSION",
    "CANCELLED",
    "CHECKPOINT_FORMAT_VERSION",
    "FAILED",
    "HARNESS_TYPE",
    "PAUSED",
    "SUCCEEDED",
    "STOPPED",
    "ActionExecutionRef",
    "BindingConflictError",
    "CancelRequestedError",
    "CheckpointBindingConflictError",
    "CheckpointCorruptError",
    "CheckpointStoreUnavailableError",
    "CompactionOptions",
    "ControlledActionResult",
    "DeepAgentsAdapter",
    "ExecutionLeaseLostError",
    "ExecutionLimits",
    "GovernedActionGateway",
    "GovernedToolMiddleware",
    "HarnessBinding",
    "HarnessCheckpointCorruptError",
    "HarnessCheckpointRecord",
    "HarnessCheckpointStore",
    "HarnessCheckpointUnavailableError",
    "HarnessPauseRequested",
    "HecateCheckpointSaver",
    "HecateManagedChatModel",
    "LargeResultOffloader",
    "ManagedModelError",
    "ManagedModelStream",
    "MessageConversionError",
    "ModelCallLimitError",
    "OffloadAccessDeniedError",
    "OffloadContext",
    "OffloadIntegrityError",
    "OffloadStore",
    "OffloadUnavailableError",
    "OutcomeUnknownBlockError",
    "RunEventCollector",
    "RunHandle",
    "RunResult",
    "StaleCheckpointWriteError",
    "StaleHarnessCheckpointWriteError",
    "ToolArgumentError",
    "ToolBridge",
    "ToolDefinition",
    "ToolExecutor",
    "ToolNotAuthorizedError",
    "ToolProposal",
    "__version__",
    "canonical_config_digest",
    "persistable_config_facts",
    "validate_binding",
]
