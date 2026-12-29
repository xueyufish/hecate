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

For version-bound evaluations, the producer emits the score only after sealing the result envelope and committing the transaction. The J03 regression deactivates the executor after scoring and before sealing. The run is recorded as completed with no result envelope, publishing returns HTTP 409, and the OTel exporter receives zero completion events.


## ASGI lifecycle repair

The production entry registers FastAPI instrumentation before the first ASGI scope can build the middleware stack. Its cached tracer resolves the app's current provider at span creation. Startup binds the SDK providers and the process-level observers. Shutdown detaches those bindings for their owner, drains the app's database bridge and stops the exporters. The same middleware records through a fresh provider on a later lifespan.

The regression drove ASGI startup and shutdown to completion through the production entry. It exercised FastAPI middleware, request counting, the exception response, production tracing composition and the SDK exporters. It substituted unrelated service startup and used synthetic request and model data.

| Production entry scenario | HTTP requests | SERVER spans | Agent spans | Agent with direct HTTP parent |
| --- | ---: | ---: | ---: | ---: |
| Original tree with registration in startup | 2 | 0 | 1 | 0 |
| Original tree with early registration as a control | 2 | 2 | 1 | 1 |
| Repaired tree, first probe flushed separately | 1 | 1 | 1 | 1 |
| Repaired tree, all probes and startup health request | 5 | 5 | 4 | 4 |

The final case includes concurrent requests and an uncaught exception with the normal HTTP 500 response. Four model spans and four tool spans match their Agent parents. Each probe recorded one duration sample per operation. The model calls contributed 52 input tokens and 20 output tokens. The OTLP collector checked traces, metrics and logs, including the evaluation event's exact allowed fields and empty body. The tests parsed all trace batches, scanned every OTLP payload for synthetic markers, and checked real Console exporter output and persisted TraceModel rows using the test SQLite fixture.

### Repair acceptance

| Case | Verification evidence |
| --- | --- |
| RB01 | The table records the failing baseline, early-registration control and repaired production path. |
| RB02–RB03 | `test_production_asgi_start_exports_http_parent` verifies one SERVER per request, direct Agent parenting and matching model and tool ancestry. |
| RB04 | The production-entry test verifies distinct concurrent traces and one metric sample per operation. `test_streaming_terminal_usage_and_cancellation` and `test_retry_preserves_actual_provider_attempts` exercise the LLM wrapper with synthetic provider responses. |
| RB05–RB06 | The production-entry test checks all OTLP payloads, allowed HTTP fields, all three signals, token counts and the content-free evaluation event. `test_console_and_trace_db_are_safe_after_restarts` queries persisted parent links and checks Console output and TraceModel metadata. |
| RB07 | The restart test, `test_failed_asgi_lifespan_releases_tracing`, `test_releases_partial_sdk_setup`, `test_older_app_shutdown_keeps_current_observers` and `test_stops_db_consumer_when_full_queue_cannot_drain` cover repeat setup, new apps, partial failures, ownership and a stalled DB drain. |
| RB08 | `test_asgi_works_without_tracing` covers disabled and missing-dependency cases. The production OTLP test disables the DB bridge. |
| RB09 | `test_governance_facts_survive_telemetry_loss` passed with PostgreSQL 16 for disabled, sampled-out and unavailable OTLP. Each mode preserved approval consumption, completed claims, pending reconciliation and decision evidence. |
| RB10 | The joint suite passed after HECA-43 merged. The observer tests verified one event from sealed and committed evidence, zero after rollback or failure to seal, no duplicate on publication or repeated receipt reads, and the same waiver audit when the observer raised. |
| RB11 | The joint suite verified SCIM expiry at the API boundary, while waiting for the dataset lock and at final flush. It also covered named dataset writes and lock release, frozen-only snapshots and publication receipt rollback. |
| RB12 | Composition order, request counting, startup health, combined MCP lifespan and shutdown passed on the HECA-43 baseline. Independent tree approval and PR CI remain pending. |

### Final joint verification

The tracing branch was rebased onto main at `52db3d00cdd8928b644b1b0c2a5e97606bd87791` after [HECA-43 merged](https://github.com/xueyufish/hecate/pull/473). The four required regression groups, health checks and the joint suite ran against that baseline. PostgreSQL 16 used separate disposable audit and publication databases bound through a dynamic loopback port. Alembic migrated the empty publication database to `009_evaluation_envelope`.

| Suite | Local result |
| --- | --- |
| Composition and observability, including the PostgreSQL audit parameter cases | 74 passed |
| Trace read boundary, plaintext persistence and Gateway attribution | 60 passed |
| LLM, LLM routing, runtime port and harness migration | 122 passed |
| Ops, audit, SIEM and SIEM integration | 107 passed |
| Health probes | 10 passed |
| Evaluation, version binding, publication receipts, observer and audit isolation | 378 passed, 1 FastAPI deprecation warning |
| Ruff lint and formatting, mypy and `git diff --check origin/main...HEAD` | Passed |

The final ASGI run reproduced the repaired counts in the table above. All four Agent spans shared the request trace and matched their SERVER parent, and the first probe had exactly one SERVER span. The collector received all three OTLP signals and one evaluation event with an empty body. Under disabled tracing, sampling out all spans and unavailable export, each PostgreSQL audit test read back the approval, completed claim, pending reconciliation and decision evidence.

The joint run included `test_scim_expiry_while_publication_waits_on_dataset`, `test_publication_expiring_at_final_flush_rolls_back_the_receipt`, `test_publication_checks_scim_deadline_at_api_boundary`, `test_named_drift_serializes_with_sample_writes`, `test_named_drift_lock_scope_and_release` and `test_frozen_named_dataset_ignores_unrelated_append`. It also covered concurrent publication evidence and receipt persistence. The observer assertions used the in-memory exporter, and the ASGI assertions used the loopback OTLP receiver.


### Original acceptance index

| Original cases | Verification evidence |
| --- | --- |
| B01 | Locked SDK and GenAI semantic convention versions are recorded above. |
| B02–B03 | `test_parallel_trace_parents_and_runtime_completion` and `test_local_deepagents_run_parents_its_model_call` exercise Runtime span completion and the local Deep Agents path. |
| B04–B09 | Production OTLP and stream regressions verify inference fields, tool fields and token counts. `test_parallel_trace_parents_and_runtime_completion` checks unreviewed tool-name fallback. |
| B10–B12 | The parallel Runtime, stream and retry cases check duration units, cancellation, attempt counts and repeat completion. `test_double_end_is_noop` covers the registry. A full operation-by-operation duration and timeout matrix remains pending. |
| B13–B14 | The production OTLP probe and parallel Runtime test verify ancestry and trace isolation. |
| B15–B16 | `test_direct_primary_key_links_without_otel_markers_remain_readable`, `test_real_otel_bridge_tree_is_readable` and `test_on_end_records_counters_and_histogram`. |
| B17–B18, B23, B25–B29 | Production OTLP and restart probes check synthetic model and tool fields, exception details, dynamic paths and headers across the OTel Console, OTLP and TraceModel sinks. |
| B19–B22, B24 | Evaluation event, header and nested-output cases provide partial coverage. The full sample, identity, credentials and structured-payload matrix remains pending. |
| B30–B31 | The production probe enables HTTP header collection and checks the allowlist. Original explicit-content and withheld-receipt scenarios remain pending. |
| B32–B34 | `test_console_when_unconfigured`, `test_releases_partial_sdk_setup`, `test_asgi_works_without_tracing` and `test_missing_otel_packages_returns_none`. |
| B35–B39, B41, B43 | PostgreSQL governance isolation covers connection failure, always-off sampling, approval consumption, outcome facts and decision evidence. B36's remote HTTP error and timeout variants remain pending. |
| B40 | The joint HECA-43 suite verified candidate and baseline executor expiry, and expiry at final flush before a receipt can commit. |
| B42 | The stream and retry tests verify dispatch counts with synthetic provider outcomes. Exporter failure combined with those dispatch counts remains pending. |
| B44–B46 | `test_queue_full_drops_span`, `test_close_drains_a_full_queue`, `test_stops_db_consumer_when_full_queue_cannot_drain` and the ASGI restart and repeated-setup assertions. |
| B47–B48 | SIEM and audit regressions passed. Direct SIEM and authoritative audit failure evidence in each telemetry fault mode remains pending. |
| B49–B53 | `test_evaluation_contract_and_emission_gating` covers the V1 example, invalid fields, optional label and local deduplication. The production probe checks the protobuf event. |
| B54–B56 | `test_committed_evaluation_exports_once_and_publication_reuses_evidence`, `test_rollback_emits_nothing_and_observation_alone_does_not_authorize_publish`, `test_unsealed_evaluation_emits_no_success` and `test_observer_modes_preserve_evaluation_gate_and_waiver_audit` passed on the baseline. |
| B57 | The post-HECA-43 joint suite passed locally. The J case evidence is listed below. |
| B58–B59 | Runtime, LLM, layering and observability regressions passed on the HECA-43 baseline. Ruff, mypy and the branch diff check passed. |
| B60 | Pending final tree approval, push and PR CI. |

| Joint case | Regression evidence after HECA-43 |
| --- | --- |
| J01–J02 | `test_committed_evaluation_exports_once_and_publication_reuses_evidence` checks one standard score event after commit. |
| J03 | `test_rollback_emits_nothing_and_observation_alone_does_not_authorize_publish` and `test_unsealed_evaluation_emits_no_success` check zero events. |
| J04 | The production probe checks every captured protobuf payload and exact allowed evaluation attributes. |
| J05–J06 | `test_observer_modes_preserve_evaluation_gate_and_waiver_audit` covers disabled and raising observers. |
| J07 | `test_committed_evaluation_exports_once_and_publication_reuses_evidence` checks the event count after publication and evidence reuse. |
| J08–J09 | `test_rollback_emits_nothing_and_observation_alone_does_not_authorize_publish` verifies that an observed event cannot grant publication and no receipt is recorded. |
| J10 | `test_observer_modes_preserve_evaluation_gate_and_waiver_audit` checks persisted waiver audit in each observer mode. |
