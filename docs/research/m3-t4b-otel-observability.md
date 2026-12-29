# M3-T4b OpenTelemetry GenAI observability

## Milestone closure

**M3-T4 is closed.** The [publication gate](m3-t4a-evaluation-envelope.md) and the observability contract passed joint acceptance in a controlled environment. The [platform plan](../refactor/enterprise-agent-platform-evolution-plan.md) tracks the remaining M3 production work separately.

| Merged work | Verified outcome |
| --- | --- |
| #470, #471, #473 · M3-T4a | Publication checks the sealed evidence and executor deadlines through the final flush. Named dataset drift checks serialize with sample writes. An unsealed versioned run emits no completion event. |
| #472, #474 · M3-T4b | HTTP instrumentation registers before ASGI startup. Agent, inference and tool spans retain their parentage. Telemetry loss does not remove approval, decision or reconciliation records. |
| #475 · HECA-45 | P2-02 is closed. The surviving app kept its own traces, token metrics and evaluation events when a peer shut down or failed during startup. Independent receivers also confirmed isolation during concurrent work and a stalled database drain. |

The final review matched [PR #475](https://github.com/xueyufish/hecate/pull/475) head `dc6c6f3ff0667a4b5dd3b5f17a49b72a164fab13` to merge commit `04c35a4afafce5810d8a1da5a30af78f90a7df9d`. Both have Git tree `81ef1fbb72533dc264cfeac799897d01bd1d8500`, the tree identified in the PR approval record. GitHub Actions passed [CI](https://github.com/xueyufish/hecate/actions/runs/52475842491), [title lint](https://github.com/xueyufish/hecate/actions/runs/52475842684) and [documentation checks](https://github.com/xueyufish/hecate/actions/runs/52475842553).

The independent review verified 888 distinct repository cases. The initial run passed 845 cases. All 39 skipped cases passed on isolated PostgreSQL, and four additional protected-receipt cases passed separately. Separate probes confirmed recovery in both P2-02 scenarios, verified the offline runner's first delivery without a manual duplicate, and kept a peer serving while a full trace queue drained. The [repair](#current-repair-evidence), [original acceptance](#current-original-acceptance-cross-reference) and [joint regression](#current-joint-regression-cross-reference) tables record the coverage.

### Production follow-up

- For each deployed model, OTLP collector and enterprise SIEM, verify field filtering, usage reconciliation, delivery failure alerts and the corresponding durable audit records. The controlled runs used synthetic inputs, local receivers and substitute upstream services.
- M3-T5 awaits the M3-T1 deployment and downstream evidence and the M3-T2 tenant revocation timeline and action reconciliation. During its PostgreSQL and S3/MinIO exercises, measure how the shared lock on `evaluation_items` affects other tenants' writes and compare with frozen-only publication. Record wait times, throughput and recovery after rollback.
- When a named integration needs an external `EvaluationBackend`, verify replacement and unavailability against the same evidence contract. This remains conditional on that integration.

## Signal mapping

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

`TRACING_ENABLED` controls the telemetry providers. An empty `OTEL_EXPORTER_OTLP_ENDPOINT` uses local Console exporters. When configured, the trace URL is used as given, with metric and event exporters using sibling `/v1/metrics` and `/v1/logs` paths. `TRACE_DB_EXPORT_ENABLED` independently controls TraceModel writes and the existing dashboard feed. Export and persistence queues have fixed bounds. Shutdown detaches the departing app's scope, drains its database bridge with a timeout and stops its providers. Other active apps keep their own resources.

Content collection is disabled. The trace allowlist admits fixed operations, reviewed model and tool names, finish reasons, token counts, HTTP methods and status codes. FastAPI URLs, dynamic routes, exception events, status descriptions, links, and arbitrary attributes are removed before batching. Runtime IDs used for trace access remain in the dedicated internal TraceModel association columns when present. Trace consumers can continue to read older persisted rows. The evaluation mapper accepts only the frozen built-in pass-rate contract and keeps a bounded in-memory set of recent event IDs for deduplication. The event ID stays local.

Approval, action claims and outcomes, required tool decision evidence, and reconciliation are committed through their existing stores. The SIEM collector receives governance events via the existing audit and decision paths. Telemetry sampling and export remain independent of these writes. OCSF export uses its typed mappings so arbitrary metadata cannot overwrite standardized security fields.

## Verification

Use disposable PostgreSQL databases. Point `DATABASE_URL` and `EVALUATION_EVIDENCE_TEST_DATABASE_URL` at the same publication test database with asyncpg, and set `HECATE_STEP6_POSTGRES_URL` for the isolated governance fixture with psycopg. Confirm the targets before migrating. Run the following from the activated worktree environment and check the skip report for missing PostgreSQL coverage.

```shell
python -m alembic upgrade head
python scripts/dev.py test tests/test_services/test_evaluation/test_publish_evidence_postgres.py tests/test_observability/ tests/test_core/test_composition_wiring.py tests/test_api/test_health.py -q -rs --tb=short
```

The observability tests exercise actual OpenTelemetry SDK spans, histograms and log records in memory and via an OTLP HTTP receiver on loopback. They cover stream completion and early close, retry counts, asynchronous parenting, queue shutdown, evaluation validation and deduplication, and request redaction. The PostgreSQL isolation test uses the existing durable harness and reads back approvals, completed claims, unresolved action facts and tool decision evidence with telemetry disabled, with all spans sampled out, and with an unreachable exporter.

The first active telemetry provider installs the process callbacks. They route each `EvaluationObservationV1` and inference attempt to the owning application lifespan. The last active provider releases the callbacks. Each app deduplicates evaluation events locally and queues sanitized logs through the SDK's bounded batch processor.

The joint tests run offline evaluation through the committed result, production callback and SDK exporter. They verify one content-free event per completion, silence after rollback, rejection of publication based on telemetry alone, and identical scoring, publication and waiver audit behavior when the observer is disabled or raises.

For version-bound evaluations, the producer emits the score only after sealing the result envelope and committing the transaction. The J03 regression deactivates the executor after scoring and before sealing. The run is recorded as completed with no result envelope, publishing returns HTTP 409, and the OTel exporter receives zero completion events.


## ASGI lifecycle repair

The production entry registers FastAPI instrumentation before the first ASGI scope can build the middleware stack. Its cached tracer resolves the app's current provider at span creation. Startup binds the SDK providers to the current app generation. Shutdown releases that generation's resources. The same middleware records through a fresh provider on a later lifespan.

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
| RB12 | Composition order, request counting, startup health, combined MCP lifespan and shutdown passed on the HECA-43 baseline. PR #474 merged and the final regression passed on the HECA-45 tree. |

### First repair verification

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

The [current B01–B60 index](#current-original-acceptance-cross-reference) supersedes the partial first-round checklist. HECA-45 completed the duration, redaction, protected-result, exporter fault, dispatch, SIEM and required-write tests. See the [joint regression index](#current-joint-regression-cross-reference) for the publication and observer cases.

## Overlapping ASGI lifespans

Each application start owns its trace, metric and log providers, evaluation deduplication and runtime span registry entries. ASGI requests and application-created tasks inherit the generation token. GenAI and evaluation resolve that token before using the single-app compatibility path. An ambiguous call or a task from a retired generation drops telemetry. Background task context, the global tracer proxy and the HTTP tracer cached by FastAPI follow the generation rules.

Two baseline runs exercised the newer app's normal shutdown and a service exception after its telemetry was bound. In each run the earlier app returned a successful response and exported its HTTP span, with no Agent span, inference Token sample or evaluation event. The same nodes check recovery by exporting the complete trace chain, histogram sample and new event to the earlier app's receiver before requesting its provider again.

All data is synthetic. The ASGI scenarios use the real entry, FastAPI instrumentation, SDK and protobuf receivers on loopback, with unrelated startup services suspended. The background evaluation test uses the actual offline runner and sealed-result callback with a synthetic model. The dispatch test uses LiteLLM's host interface with a stub upstream and measures calls at the actual quota sink boundary using a substitute sink. PostgreSQL publication and governance use separate disposable databases. The audit failure uses a database constraint in the isolated governance schema so the real required decision commit fails. Its business path consumes the approval before persisting the required judgment and refuses the action when that write fails. The downstream SIEM test uses the real collector and OCSF formatter with a capture or rejecting sink. The queue fault stalls the actual trace DB consumer. Local Console and TraceModel assertions use the SQLite test fixtures.

Protected result contract checks include `test_ordinary_registry_receipt_replays_only_with_original_route`, `test_ledger_claimed_write_withholds_without_event_store`, `test_resume_unknown_outcome_goes_to_human_review`, `test_platform_offload_keeps_resource_receipts_out_of_generic_storage` and `test_platform_offload_refuses_legacy_metadata_before_reading_result_body`. The observation sink tests supply distinct protected, withheld and unknown outcome markers and Offload references to the runtime adapter. Console and OTLP assertions also check positive allowlist fields.

### Current repair evidence

| Case | Scenario | Evidence and assertion |
| --- | --- | --- |
| RC01 | Two original failures | `test_earlier_app_still_exports_after_later_app_leaves` with `shutdown` and `startup-failure` observed HTTP 200 and a SERVER span with zero GenAI metrics and events on the baseline. After the repair it checks an intact chain, provider identity, receiver-specific Token totals and an evaluation event. |
| RC02 | Restart and idempotence | `test_routes_package_global_tracer`, the restart test and the stale-scope test cover cached tracers, generation replacement, repeated setup and teardown. |
| RC03 | Concurrent owners | `test_two_rounds_of_concurrent_production_requests` checks each receiver separately, including distinct trace IDs, model and tool ancestors, token totals and evaluation scores. |
| RC04 | Oldest leaves first | `test_teardown_keeps_survivor_work_and_drops_ended_task[oldest]` preserves an in-flight runtime tool, actual LLM stream and new score of the survivor. |
| RC05 | Newest leaves first | The original shutdown regression compares separate receivers and checks that reconfiguring the survivor returns the same provider. |
| RC06 | Startup failure and recovery | The original startup-failure regression covers service failure after binding. The partial-SDK peer parameters restart that app and verify the recovered receiver. |
| RC07 | Middle leaves first | The three-app parameter shuts down the middle and then the newest app, and checks signals only at the surviving app. |
| RC08 | In-flight and cancelled work | The teardown test finishes live runtime and LLM operations after peer departure. The stale-scope and streaming cases check cancellation and context restoration. |
| RC09 | Disabled, optional and ambiguous owners | The degradation matrix and stale-task assertions exercise no borrowing, including both startup orders and single-app compatibility. |
| RC10 | Deduplication and offline background routing | The teardown test repeats the same event and emits a fresh one. The background test runs a real committed evaluation with another app active. |
| RC11 | Bounded shutdown | The stalled-consumer, queue saturation, receiver-fault and startup/shutdown exception nodes exercise cleanup and verify the applications still serve. |
| RC12 | Production entry rerun | The double-round probe executes twelve concurrent requests per app per round, plus a separate startup check, and validates all traces, status codes and export totals. The MCP lifespan test verifies its composition. |
| RC13 | Operation and terminal matrix | B10–B12. |
| RC14 | Sensitive field matrix | B19–B22 and B24. |
| RC15 | Explicit collection and protected results | B30–B31. |
| RC16 | Exporter faults | B36. |
| RC17 | Business dispatch, approval and accounting | B42. |
| RC18 | Governance and SIEM fault combinations | B47–B48. |
| RC19 | Tree and PR | Passed. See [milestone closure](#milestone-closure) for the approved tree, merge commit and GitHub checks. |

### Current original acceptance cross-reference

| Case | Scenario | Evidence and assertion |
| --- | --- | --- |
| B01 | Locked SDK and GenAI semantic convention | Project lock and the production SDK and protobuf tests exercise the documented versions. |
| B02 | Runtime Agent instrumentation | `test_parallel_trace_parents_and_runtime_completion` checks native Agent span completion. |
| B03 | Deep Agents model ancestry | `test_local_deepagents_run_parents_its_model_call` checks the local backend model parent. |
| B04 | LiteLLM span | `test_two_rounds_of_concurrent_production_requests` checks model ancestry. `test_export_fault_does_not_repeat_model_tool_approval_or_billing` drives actual host dispatch and observes one chat span per SDK dispatch. |
| B05 | Model and provider fields | `test_actual_otlp_signals_and_fastapi_redaction` and `test_streaming_terminal_usage_and_cancellation` check the admitted model fields. |
| B06 | Tool span and tool name | The production probe checks the reviewed suffix. `test_parallel_trace_parents_and_runtime_completion` checks fallback for an unreviewed tool name. |
| B07 | Input and output counts | The concurrent production test checks per-receiver input and output histograms. |
| B08 | Provider/cache usage | `test_streaming_terminal_usage_and_cancellation` checks cache subsets, terminal usage and no tokens on cancellation. |
| B09 | Invalid or absent usage | `test_retry_preserves_actual_provider_attempts` checks that invalid provider values are omitted. The streaming test checks zero token samples for cancellation. |
| B10 | Agent terminations | `test_genai_terminal_signals_are_seconds_and_complete_once` exercises INTERNAL and CLIENT Agent spans with a controlled clock. |
| B11 | Model terminations | The same operation matrix exercises CLIENT chat for success, exception, timeout, cancellation and repeated completion. |
| B12 | Tool terminations | The same operation matrix exercises INTERNAL tool spans and checks fixed classification and a single finite, nonnegative duration in seconds. |
| B13 | Parentage | `test_two_rounds_of_concurrent_production_requests` checks direct SERVER to Agent parenting and model and tool ancestry. |
| B14 | Trace isolation | The concurrent production test compares trace sets at separate receivers and validates each trace independently. |
| B15 | Legacy Trace reads | `test_direct_primary_key_links_without_otel_markers_remain_readable` checks direct read compatibility. |
| B16 | Trace bridge and counters | `test_real_otel_bridge_tree_is_readable` and `test_on_end_records_counters_and_histogram` check persisted parentage and counters. |
| B17 | Prompt redaction | `test_classified_content_cannot_enter_observation_sinks[otlp]` scans all signals and positive allowlist attributes. |
| B18 | Response redaction | `test_classified_content_cannot_enter_observation_sinks[console]` checks Console output and visible TraceModel metadata. |
| B19 | Evaluation sample and reference answer | Both classified-content parameters check distinct sample and reference markers. `test_committed_background_evaluation_uses_its_app` verifies the actual offline completion score. |
| B20 | Tenant and actor identity | The classified-content tests check synthetic subject and tenant markers across SDK payloads and TraceModel metadata. The governance matrix checks the existing OCSF Authorization shape. |
| B21 | Credentials and connection strings | The classified-content tests supply distinct authorization and connection markers. The live exporter fault test supplies a response-body marker and checks diagnostics. |
| B22 | Nested values and keys | The classified-content tests supply serialized objects, arrays and a distinctive nested key at the telemetry boundary. The OCSF assertion rejects raw tool data. |
| B23 | Request URL and headers | The production HTTP and classified-content tests send dynamic paths and explicitly request sensitive header capture. |
| B24 | Exception, status, scope and links | The classified-content tests decode protobuf, check absent exception events, links and status descriptions and verify sanitized names and scope. |
| B25 | Tool arguments | The production probe adds tool-call attributes. The classified-content and governance tests reject raw argument markers. |
| B26 | Tool results | The production probe and classified-content tests insert result values through the SDK and runtime span adapter and check their absence. |
| B27 | Console output | `test_console_and_trace_db_are_safe_after_restarts` and the Console classified-content parameter verify positive mapped signals and marker absence. |
| B28 | TraceModel metadata | The classified-content tests read stored rows. The restart test checks correlation with the HTTP parent. |
| B29 | OTLP serialization | The concurrent and classified-content tests inspect batches for traces, metrics and logs at the loopback receiver. |
| B30 | Explicit collection | The production HTTP and classified-content tests set `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST`. Hecate exposes no GenAI body capture switch. The tests submit explicit content attributes to the actual SDK to verify the output allowlist. |
| B31 | Protected, withheld and unknown tool results | The classified-content parameters submit synthetic outcomes and Offload references to the runtime adapter. The protected receipt, withheld action, unknown outcome and Offload nodes below exercise the real business contracts separately. |
| B32 | Console fallback | `test_console_when_unconfigured` checks exporter selection. |
| B33 | Partial SDK cleanup | `test_releases_partial_sdk_setup` checks initialized-provider cleanup and `test_degraded_peer_cannot_borrow_active_telemetry` checks survivor export and peer recovery. |
| B34 | Disabled and missing dependencies | `test_asgi_works_without_tracing` and the degraded-peer matrix cover both conditions and the peer startup orders. |
| B35 | Governance during telemetry loss | `test_governance_facts_survive_telemetry_loss` reads authority from a separate PostgreSQL session. |
| B36 | Unreachable, rejected and delayed exports | The governance fault matrix covers a bound unreachable endpoint. `test_real_export_failures_do_not_escape_asgi` reads requests for all signals from the non-success, retryable and delayed HTTP receiver. |
| B37 | Sampling independence | The governance matrix uses an actual always-off trace sampler and verifies committed facts. |
| B38 | Approval consumption | The governance matrix checks the consumed binding and invocation in PostgreSQL for all applicable cases. |
| B39 | Action outcome facts | The governance matrix reads the settled action claim from the authoritative store. |
| B40 | Identity and publication transaction | The RA nodes below exercise candidate and baseline cutoff and a final-flush rollback against PostgreSQL. |
| B41 | Pending reconciliation | The governance matrix reads the unresolved action and confirms `pending_reconciliation` without an outcome. |
| B42 | Retry, cancellation and billing under export fault | The crossed dispatch test counts model attempts, actual tool dispatch, approved-action consumption and quota writes across successful and failed export. |
| B43 | Decision evidence independence | The governance matrix reads the decision row separately and checks fail-closed dispatch when the database rejects the required write. |
| B44 | Queue saturation | `test_queue_full_drops_span` and the queue-full governance parameters fill the bounded persistence queue. |
| B45 | Bounded drain | `test_close_drains_a_full_queue` and `test_stops_db_consumer_when_full_queue_cannot_drain` cover a draining and stalled consumer. |
| B46 | Restart and teardown | `test_stale_scope_cleanup_and_cancel_cannot_change_restarted_app` checks restart resource identity, stale cleanup and cancellation. |
| B47 | SIEM success and failure | The governance matrix checks one normalized OCSF Authorization event or one attempted failed delivery and its diagnostic. |
| B48 | Authoritative audit write failure | The PostgreSQL constraint rejects the production decision write. The governance command refuses dispatch, and the readback finds no evidence row or SIEM authorization event. |
| B49 | Frozen V1 | `test_evaluation_contract_and_emission_gating` validates the event schema, identity and timestamp rules. |
| B50 | Evaluation allowlist | That event test and the production OTLP probe check score name, value and optional label. |
| B51 | Finite score | `test_evaluation_contract_and_emission_gating` checks invalid values and valid bounds. |
| B52 | Content-free event | `test_committed_background_evaluation_uses_its_app` and production OTLP decode check the empty event body and approved fields. |
| B53 | Local event deduplication | `test_teardown_keeps_survivor_work_and_drops_ended_task` checks duplicate suppression and new scores across peer teardown. |
| B54 | Committed completion | The production background evaluation test checks a committed envelope through the real callback. |
| B55 | No event on rollback or missing envelope | `test_rollback_emits_nothing_and_observation_alone_does_not_authorize_publish` and `test_unsealed_evaluation_emits_no_success` verify zero completion events. |
| B56 | Publication cannot consume telemetry | The evaluation integration tests check evidence reuse, force rejection and waiver audit without relying on telemetry. |
| B57 | Joint acceptance | The RA, RB and J evidence below covers the publication and observability boundaries together. |
| B58 | Engineering checks | The delivery evidence records `scripts/dev.py check all` and the branch diff check. |
| B59 | Layering and Runtime | The Runtime self-sufficiency, kernel purity, architecture layering and execution contract-purity suites exercise the repository boundaries. |
| B60 | Tree approval and PR checks | Passed. PR #475 merged with the reviewed tree. [Delivery evidence](#milestone-closure) records the commit comparison and CI runs. |

### Current joint regression cross-reference

| Case | Scenario | Evidence and assertion |
| --- | --- | --- |
| RA01 | Scoped baseline reproduction | The original HECA-43 baseline is recorded in [the T4a acceptance record](m3-t4a-evaluation-envelope.md#heca-43-publication-consistency-verification). The PostgreSQL group retests identity expiry and named dataset transaction cases. |
| RA02 | Cutoff | `test_publication_checks_scim_deadline_at_api_boundary` checks the decision before and at expiry. |
| RA03 | Candidate lock wait | `test_scim_expiry_while_publication_waits_on_dataset[candidate]` checks expiry during the lock wait and zero writes. |
| RA04 | Baseline lock wait | `test_scim_expiry_while_publication_waits_on_dataset[baseline]` isolates expiry to the baseline executor. |
| RA05 | Final flush | `test_publication_expiring_at_final_flush_rolls_back_the_receipt` checks rollbacks of pointer, receipt and audit. |
| RA06 | Force and waiver | `test_force_rejects_incomplete_without_bypass_audit` and `test_force_outcome_and_bypass_audit_coexist` distinguish invalid evidence from a quality waiver. |
| RA07 | Executor compatibility | The SCIM boundary and publication access suites cover local, directory and cross-workspace identity. |
| RA08 | Named insert | `test_named_drift_serializes_with_sample_writes[insert]` checks lock order, digest change and no extra receipt. |
| RA09 | Update, delete and concurrent live evidence | The update/delete parameters, `test_live_snapshot_insert_waits_for_publication_transaction` and `test_concurrent_publication_rechecks_the_committed_baseline` check the lock and snapshot contracts. |
| RA10 | Drift policy and off/warn | `test_frozen_named_dataset_ignores_unrelated_append` and `test_unavailable_reader_requires_evidence_and_warn_records_reason` cover configured modes. |
| RA11 | Lock scope and release | `test_named_drift_lock_scope_and_release` checks observer sessions and release after rollback. |
| RA12 | Event reuse | `test_committed_result_emits_once_and_gate_reuses_it`, the final commit failure test and the observer suite check once-only committed observation. |
| RB01 | ASGI registration | The production entry test checks a fresh ASGI startup and first HTTP trace. |
| RB02 | One SERVER | The concurrent and production entry tests check unique SERVER spans per request. |
| RB03 | Parentage | The two-receiver test checks direct parent links and matching trace IDs. |
| RB04 | Concurrency and LLM | The two-round, crossed dispatch and in-flight streams cover overlap, cancellation and retries. |
| RB05 | Redaction | The classified-content parameters cover OTLP, Console and TraceModel. The production probe also checks exception responses. |
| RB06 | Signal export | The production entry test decodes all three OTLP signals and validates token and score increments. |
| RB07 | Lifecycle isolation | The shutdown/startup-failure regressions, three-app teardown, stale-scope and DB consumer tests cover lifecycle ownership. |
| RB08 | Optional telemetry | The disabled, missing-dependency and partial-SDK peer matrix checks both startup orders. |
| RB09 | PostgreSQL governance | The cross-product and crossed dispatch tests validate authority separately from export. |
| RB10 | Evaluation and waiver | The observer integration suite checks committed delivery, rollback, unsealed runs and waiver audit with a failing observer. |
| RB11 | Joint publication | After #473, the PostgreSQL tests reran candidate and baseline expiry, named dataset drift and receipt rollback alongside the observer tests. |
| RB12 | Composition and shutdown | Composition order, request counting, startup health, `test_mcp_combined_lifespan_preserves_http_tracing`, restart and stalled-consumer tests passed. |
| J01 | Real offline run | `test_committed_background_evaluation_uses_its_app` executes the offline runner from a startup-created task. |
| J02 | Sealed commit | The background and committed-observer tests check a sealed envelope plus one event. |
| J03 | Rollback and unsealed run | The rollback and unsealed observer tests check zero completion events. |
| J04 | Standard content-free event | The production OTLP tests parse the event name and exact allowed attributes. |
| J05 | Disabled observer | `test_observer_modes_preserve_evaluation_gate_and_waiver_audit` checks the disabled mode. |
| J06 | Raising observer | The same observer-mode test checks score and gate behavior when the callback raises. |
| J07 | No duplicate publication event | `test_committed_evaluation_exports_once_and_publication_reuses_evidence` checks publish and repeated receipt reads. |
| J08 | No authority from observation alone | The rollback and observation-only test checks rejection without trusted evidence. |
| J09 | Force still blocked | The same test exercises both force values while checking that no receipt commits. |
| J10 | Waiver audit | The observer-mode test reads the persisted waiver audit. |
