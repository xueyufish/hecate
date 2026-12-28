# M3-T4b OpenTelemetry GenAI observability

Hecate uses [GenAI semantic conventions v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0). The locked environment has OTel API, SDK and OTLP HTTP 1.44.0, plus Python semantic conventions and FastAPI instrumentation 0.65b0. The Python package provides common GenAI attributes and evaluation score fields. Its generated metrics still include the older client operation duration and token usage names. Hecate keeps the v0.1.0 mappings in one module and uses the existing SDK histogram and named log-event APIs.

| Operation | Span and kind | Metrics and unit |
| --- | --- | --- |
| In-process execution or recovery | `invoke_agent`, INTERNAL | `gen_ai.invoke_agent.duration` in seconds |
| Client invocation | `invoke_agent`, CLIENT for explicit client instrumentation | `gen_ai.client.invoke_agent.duration` in seconds |
| LiteLLM chat | `chat {model}` for reviewed models, CLIENT | `gen_ai.client.inference.duration` in seconds, plus `gen_ai.client.inference.operation.input_tokens` and `gen_ai.client.inference.operation.output_tokens` in tokens |
| Tool dispatch | `execute_tool {tool}` for reviewed tools, INTERNAL | `gen_ai.execute_tool.duration` in seconds |
| Committed evaluation observation | `gen_ai.evaluation.result` named log event | Evaluation name, finite score and optional score label |

Model measurements use the provider's reported input and output counts. Cache counts are subsets of input usage when the provider reports them. Missing or invalid counts produce zero samples in the token histograms. Usage attributes are omitted when unavailable, and Hecate's budget accounting continues to read its existing cost inputs. The application emits one observation per LiteLLM call it makes. Retries internal to the provider SDK are outside that boundary.

## Collection and export

`TRACING_ENABLED` controls the telemetry providers. An empty `OTEL_EXPORTER_OTLP_ENDPOINT` uses local Console exporters. When configured, the trace URL is used as given, with metric and event exporters using sibling `/v1/metrics` and `/v1/logs` paths. `TRACE_DB_EXPORT_ENABLED` independently controls TraceModel writes and the existing dashboard feed. Export and persistence queues have fixed bounds. Shutdown detaches the process tracer, stops the app's providers, and drains the database bridge with a timeout.

Content collection is disabled. The trace allowlist admits fixed operations, reviewed model and tool names, finish reasons, token counts, HTTP methods and status codes. FastAPI URLs, dynamic routes, exception events, status descriptions, links, and arbitrary attributes are removed before batching. Runtime IDs used for trace access remain in the dedicated internal TraceModel association columns when present. Trace consumers can continue to read older persisted rows. The evaluation mapper accepts only the frozen built-in pass-rate contract and keeps a bounded in-memory set of recent event IDs for deduplication. The event ID stays local.

Approval, action claims and outcomes, required tool decision evidence, and reconciliation are committed through their existing stores. The SIEM collector receives governance events via the existing audit and decision paths. Telemetry sampling and export remain independent of these writes. OCSF export uses its typed mappings so arbitrary metadata cannot overwrite standardized security fields.

## Verification

The observability tests exercise actual OpenTelemetry SDK spans, histograms and log records in memory and via an OTLP HTTP receiver on loopback. They cover stream completion and early close, retry counts, asynchronous parenting, queue shutdown, evaluation validation and deduplication, and request redaction. The PostgreSQL isolation test uses the existing durable harness and reads back approvals, completed claims, unresolved action facts and tool decision evidence with telemetry disabled, with all spans sampled out, and with an unreachable exporter.

The app installs the merged HECA-40 `EvaluationObservationV1` callback after the telemetry providers start and detaches it before shutting them down. The observer hands the sanitized log to the SDK's bounded batch processor.

The joint tests run offline evaluation through the committed result, production callback and SDK exporter. They verify one content-free event per completion, silence after rollback, rejection of publication based on telemetry alone, and identical scoring, publication and waiver audit behavior when the observer is disabled or raises.

J03 remains blocked for results with complete scores that cannot be sealed. If the executor becomes inactive after scoring, the runner commits a completed run with no result envelope and emits a pass-rate event. The publication gate correctly returns HTTP 409. The V1 callback carries only the score and observation metadata, so the producer must check the presence of the sealed envelope before emitting. Run the reproduction with `python scripts/dev.py test tests/test_observability/test_evaluation_observer_integration.py -k unsealed -q --tb=short`.
