"""GenAI span and metric conventions from semantic-conventions-genai v0.1.0."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from time import monotonic
from typing import Any, TypeGuard

from hecate.ops.telemetry import lifecycle

logger = logging.getLogger(__name__)

SCOPE = "hecate.genai"
VERSION = "0.1.0"
OPERATION = "gen_ai.operation.name"
PROVIDER = "gen_ai.provider.name"
REQUEST_MODEL = "gen_ai.request.model"
RESPONSE_MODEL = "gen_ai.response.model"
TOOL_NAME = "gen_ai.tool.name"
FINISH_REASONS = "gen_ai.response.finish_reasons"
ERROR_TYPE = "error.type"
INPUT_TOKENS = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
CACHE_READ = "gen_ai.usage.cache_read.input_tokens"
CACHE_WRITE = "gen_ai.usage.cache_write.input_tokens"

# Dynamic connector names, tenant model aliases and fine-tunes may contain PII.
TOOL_NAMES = frozenset(
    {
        "execute_code",
        "file_read",
        "file_write",
        "get_time",
        "knowledge_search",
        "memory_search",
        "read_file",
        "request_input",
        "web_search",
        "write_file",
    }
)
MODEL_NAMES = frozenset(
    {
        "gpt-4",
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4.1-nano",
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "o1",
        "o3",
        "o4-mini",
        "claude-3-5-sonnet",
        "claude-sonnet-4-5",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "deepseek-chat",
        "deepseek-reasoner",
    }
)
PROVIDERS = {
    "openai": "openai",
    "azure": "azure.ai.openai",
    "anthropic": "anthropic",
    "bedrock": "aws.bedrock",
    "gemini": "gcp.gemini",
    "vertex_ai": "gcp.vertex_ai",
    "mistral": "mistral",
    "ollama": "ollama",
    "cohere": "cohere",
    "deepseek": "deepseek",
}
OPERATIONS = frozenset({"chat", "execute_tool", "invoke_agent"})
REASONS = frozenset({"stop", "length", "tool_calls", "content_filter", "error", "end_turn", "max_tokens"})
ERRORS = frozenset({"timeout", "cancelled", "connection_error", "_OTHER"})

DURATION = {
    ("chat", True): "gen_ai.client.inference.duration",
    ("invoke_agent", False): "gen_ai.invoke_agent.duration",
    ("invoke_agent", True): "gen_ai.client.invoke_agent.duration",
    ("execute_tool", False): "gen_ai.execute_tool.duration",
}
SECONDS_BUCKETS = (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92)
TOKEN_BUCKETS = (1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864)


# The standalone tracer hook is used by callers outside an application lifespan.
# Application startup always binds its own Signals on the generation.
_tracer: Any = None


@dataclass(frozen=True)
class Signals:
    """The tracer and bounded set of instruments for one SDK configuration."""

    tracer: Any
    instruments: Mapping[str, Any]


def make_signals(tracer: Any, meter: Any = None) -> Signals:
    """Create GenAI instruments on the supplied generation's meter."""
    instruments = {}
    if meter is not None:
        for name in DURATION.values():
            instruments[name] = meter.create_histogram(
                name, unit="s", explicit_bucket_boundaries_advisory=SECONDS_BUCKETS
            )
        for direction in ("input", "output"):
            name = f"gen_ai.client.inference.operation.{direction}_tokens"
            instruments[name] = meter.create_histogram(
                name, unit="{token}", explicit_bucket_boundaries_advisory=TOKEN_BUCKETS
            )
    return Signals(tracer, instruments)


def _signals() -> Signals | None:
    scope = lifecycle.current()
    resources = scope.resources if scope is not None else None
    if resources is not None:
        return resources.signals
    if _tracer is not None and lifecycle.is_standalone():
        return Signals(_tracer, {})
    return None


def tracer() -> Any:
    """Return the current app tracer, if telemetry is configured."""
    signals = _signals()
    return signals.tracer if signals is not None else None


def token_count(value: Any) -> TypeGuard[int]:
    """Validate an unsigned token count in the SDK's integer range."""
    return type(value) is int and 0 <= value < 2**63


def classify_error(error: BaseException) -> str:
    """Return a fixed error class without reading exception text."""
    if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
        return "cancelled"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "connection_error"
    return "_OTHER"


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


class Operation:
    """Record one admitted Agent, inference or tool operation."""

    def __init__(
        self,
        name: str,
        *,
        model: str | None = None,
        tool: str | None = None,
        client: bool = False,
        parent: Any = None,
        span_tracer: Any = None,
        signals: Signals | None = None,
    ) -> None:
        self.name = name
        self._metric_name = DURATION.get((name, client))
        self._started = monotonic()
        signals = signals if signals is not None else _signals()
        self._instruments = signals.instruments if signals is not None else {}
        self._finished = False
        self.span: Any = None
        self.attributes: dict[str, Any] = {OPERATION: name}
        if name == "execute_tool" and isinstance(tool, str) and tool in TOOL_NAMES:
            self.attributes[TOOL_NAME] = tool
        if name == "chat" and model:
            prefix, sep, model_name = model.partition("/")
            if not sep:
                model_name = prefix
                if prefix.startswith(("gpt-", "o1", "o3", "o4")):
                    prefix = "openai"
                elif prefix.startswith("deepseek-"):
                    prefix = "deepseek"
                else:
                    prefix = ""
            if provider := PROVIDERS.get(prefix):
                self.attributes[PROVIDER] = provider
            if model_name in MODEL_NAMES:
                self.attributes[REQUEST_MODEL] = model_name
        safe_suffix = self.attributes.get(REQUEST_MODEL) or self.attributes.get(TOOL_NAME)
        span_name = f"{name} {safe_suffix}" if safe_suffix else name
        target = span_tracer
        if target is None and signals is not None:
            target = signals.tracer
        if target is not None:
            try:
                from opentelemetry.trace import SpanKind

                self.span = target.start_span(
                    span_name,
                    context=parent,
                    kind=SpanKind.CLIENT if client else SpanKind.INTERNAL,
                    attributes=self.attributes,
                )
            except Exception:
                logger.debug("GenAI span start failed")

    @contextmanager
    def activate(self) -> Iterator[Operation]:
        """Set this operation as the parent of calls made in this scope."""
        token = None
        if self.span is not None:
            with suppress(Exception):
                from opentelemetry import context, trace

                token = context.attach(trace.set_span_in_context(self.span))
        try:
            yield self
        except BaseException as error:
            self.finish(error=classify_error(error))
            raise
        finally:
            if token is not None:
                with suppress(Exception):
                    context.detach(token)

    def finish(
        self, *, error: str | None = None, usage: Any = None, response_model: Any = None, reason: Any = None
    ) -> None:
        """Complete a span and its metrics once, even after a failed export."""
        if self._finished:
            return
        self._finished = True
        if error in ERRORS:
            self.attributes[ERROR_TYPE] = error
        if self.name == "chat":
            try:
                self._set_usage(usage)
                if isinstance(response_model, str) and response_model in MODEL_NAMES:
                    self.attributes[RESPONSE_MODEL] = response_model
                if isinstance(reason, str) and reason in REASONS:
                    self.attributes[FINISH_REASONS] = (reason,)
            except Exception:
                logger.debug("Invalid inference attributes")
        if self.span is not None:
            try:
                from opentelemetry.trace import StatusCode

                self.span.set_attributes(self.attributes)
                if error:
                    self.span.set_status(StatusCode.ERROR)
            except Exception:
                logger.debug("GenAI span attribute update failed")
            finally:
                with suppress(Exception):
                    self.span.end()
        try:
            self._record_metrics()
        except Exception:
            logger.debug("GenAI metric recording failed")

    def capture_inference(self, response: Any) -> None:
        """Capture only approved fields from a response or a streaming chunk."""
        usage = _field(response, "usage")
        if usage is not None:
            self._set_usage(usage)
        model = _field(response, "model")
        if isinstance(model, str) and model in MODEL_NAMES:
            self.attributes[RESPONSE_MODEL] = model
        choices = _field(response, "choices")
        if choices:
            reason = _field(choices[0], "finish_reason")
            if isinstance(reason, str) and reason in REASONS:
                self.attributes[FINISH_REASONS] = (reason,)

    def complete_inference(self, error: BaseException | None) -> None:
        """Finish an inference dispatch with a fixed error class."""
        if error is not None:
            for key in (INPUT_TOKENS, OUTPUT_TOKENS, CACHE_READ, CACHE_WRITE):
                self.attributes.pop(key, None)
        self.finish(error=classify_error(error) if error is not None else None)

    def _set_usage(self, usage: Any) -> None:
        counts = (
            (INPUT_TOKENS, "prompt_tokens", "input_tokens"),
            (OUTPUT_TOKENS, "completion_tokens", "output_tokens"),
            (CACHE_READ, "cached_tokens", "cache_read_tokens"),
            (CACHE_WRITE, "cache_creation_input_tokens", "cache_write_tokens"),
        )
        prompt_details = _field(usage, "prompt_tokens_details")
        for attribute, provider_key, normalized_key in counts:
            value = _field(usage, provider_key)
            if value is None:
                value = _field(usage, normalized_key)
            if value is None and attribute == CACHE_READ:
                value = _field(prompt_details, "cached_tokens")
            if token_count(value):
                self.attributes[attribute] = value

    def _record_metrics(self) -> None:
        dimensions = {
            key: value
            for key, value in self.attributes.items()
            if key in (OPERATION, PROVIDER, REQUEST_MODEL, RESPONSE_MODEL, ERROR_TYPE, TOOL_NAME)
        }
        if self._metric_name and (duration := self._instruments.get(self._metric_name)) is not None:
            duration.record(monotonic() - self._started, attributes=dimensions)
        if self.name == "chat":
            for direction, key in (("input", INPUT_TOKENS), ("output", OUTPUT_TOKENS)):
                instrument = self._instruments.get(f"gen_ai.client.inference.operation.{direction}_tokens")
                if instrument is not None:
                    instrument.record(self.attributes.get(key, 0), attributes=dimensions)


def start_inference(model: str) -> Operation | None:
    """Start an inference attempt when either tracing or metrics are enabled."""
    if (signals := _signals()) is None:
        return None
    return Operation("chat", model=model, client=True, signals=signals)
