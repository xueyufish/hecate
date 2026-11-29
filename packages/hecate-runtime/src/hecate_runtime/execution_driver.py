"""Runtime-internal execution driver seam for the shared execution service.

The shared execution application service drives one assembled execution without
knowing which mechanism produces the event stream. ``ExecutionDriver`` is the
minimal contract covering exactly that consumed face; the Agent Controller
driver is its consumer (the Workflow/Pregel driver retired with the graph
stack in M1-T2). This seam is internal to the runtime domain — it is
deliberately not an external-runtime plugin framework. ``resume_value`` is
opaque here: each driver interprets its own recovery semantics (the
controller replays its accepted-decision chain).
"""

from __future__ import annotations

import abc
import uuid
from collections.abc import AsyncIterator
from typing import Any

from hecate_runtime.types import StreamMode


class ExecutionDriver(abc.ABC):
    """Minimal execution face consumed by the shared execution service.

    Implementations return an async event iterator for one execution. The
    iterator must support early ``aclose()``: the service closes the stream on
    unknown-outcome stops and cooperative cancellation, and a closed stream
    must not leave background execution behind. ``resume_value`` is an opaque
    continuation payload whose interpretation belongs to the concrete driver.
    """

    @abc.abstractmethod
    def execute(
        self,
        session_id: uuid.UUID,
        initial_input: dict[str, Any] | None = None,
        execution_mode: str = "conversational",
        stream_mode: StreamMode = StreamMode.VALUES,
        resume_value: Any = None,
    ) -> AsyncIterator[Any]:
        """Yield engine events for one execution of the assembled mechanism."""
