# Versioned evaluation evidence for agent publication

An authenticated offline evaluation of a committed agent version can produce a V1 envelope. The built-in runner saves that envelope alongside its scores and completed status. The publication reader checks the envelope against the tenant, asset version, dataset, execution identity, and current authoritative rows before the quality policy uses it.

## Evidence fields

| V1 field | Source |
| --- | --- |
| Result, workspace, organization | The completed run and the active workspace's organization |
| Asset identity and configuration | The committed agent version and frozen execution definition, including its pinned references |
| Dataset identity and version | A named dataset version or the digest of the frozen live snapshot |
| Snapshot digest and evaluation scope | Frozen entries, selected sample IDs, built-in deterministic metrics and recorded exemptions |
| Evaluator and model configuration | The actual resolved evaluators, scoring threshold and versioned model configuration |
| Tool configuration | Registered workspace tools selected by execution policy, checked at run start, completion and publication |
| Producer and execution identity | Built-in offline runner and the authenticated user recorded at the task trigger |
| Execution status and times | The server's run start and completion timestamps, with the completion time anchoring a seven-day validity period |
| Metrics, coverage and evidence references | Verified deterministic score rows for each required sample and metric pair |
| Provenance | The triggering task, agent answer source, validity policy and frozen execution definition digest |

The reader rejects expired and future results, inactive actors and memberships, deleted evidence, wrong tenants, changed live snapshots, and inconsistencies between the envelope and persisted evidence. Directory-backed identities must be current and have no restriction since the run started. Named snapshots remain bound to their named version. An enabled drift check also compares their content with the live dataset.

## Publishing and history

Require mode blocks when evidence fails verification. A caller who can publish may use the JSON boolean `force` to waive a failing quality threshold with complete evidence. The audit and publication receipt identify the operator, result, evidence references, waived signals and decision. Warn mode records the failed signals and continues through the existing governance checks. An unset gate publishes with the gate off.

Publication locks the asset row before reading the policy, target and baseline. The evidence reader holds shared row locks on the mutable records it verifies. After locking the dataset and any named version, a live candidate or a named candidate with drift checking enabled takes a PostgreSQL SHARE lock on `evaluation_items`. It then reads and locks the sample rows in order before reading the scores. The table lock covers new rows and lasts until the publication commits or rolls back. Inserts, updates and deletes in other datasets and tenants also wait while that lock is held. A named version with drift checking disabled uses its frozen entries and still verifies that referenced samples exist.

The publication transaction keeps the verified directory executor's deadline internally. After evidence reads and again after the final flush in require mode, it reads the UTC clock once and checks the envelope and executor deadlines for both the candidate and any regression baseline. A directory deadline is invalid at equality. The API commits the pointer, receipt and any waiver audit together. An executor expiry returns the executor-unavailable reason, and an envelope expiry returns the evidence-expired reason.

Migration `009_evaluation_envelope` adds nullable actor and envelope columns. Existing runs remain available for reporting. They remain unverified for new require-mode publication until a fresh eligible evaluation completes. Previously published versions keep their publication pointer. System-scope triggers without a verifiable workspace member leave the result reportable and unverified.

## Observation interface

`EvaluationObservationV1` and `EvaluationObserver` are exported from `hecate.ops.evaluation.observation` with these functions.

```python
def install_evaluation_observer(observer: EvaluationObserver | None) -> None: ...
def emit_evaluation_observation(event: EvaluationObservationV1) -> None: ...
```

There is one best-effort callback. Installing `None` removes it. Callback implementations must return promptly and queue any remote export. The event carries only its schema version, opaque event ID, UTC completion time, metric name, finite value, optional label and built-in source. The stable UUID is derived from the result and metric. The score is the pass rate over complete, active deterministic coverage. The built-in projection leaves the label unset because the item threshold does not also define an overall pass-rate threshold. The publisher uses the envelope and never consults the observation callback.

## Acceptance evidence

| Acceptance | Verification |
| --- | --- |
| A01 | Existing force baseline in `test_agent_versioning.py` and revised blocking assertion |
| A02–A06 | V1 shape, types and time validation in `test_result_envelope.py` |
| A07–A16 | Frozen binding and score coverage in `test_agent_version_evaluation_binding.py`, with tampering, revocation and history cases in `test_result_envelope.py` |
| A17–A28 | Version gate, reader failure handling, strict force and audited quality waiver in the publication API and receipt tests |
| A29–A31 | Drift, regression and Judge isolation in the binding and evaluation service suites |
| A32 | Separate PostgreSQL transactions exercise serialized publication, dataset insertion and rollback at expiry |
| A33–A42 and J01–J10 | Observation contract and lifecycle tests with a local observer, plus the independent quality waiver audit and receipt tests |
| A43–A44 | Evaluation report regressions and empty and populated database upgrades |
| A45–A47 | PostgreSQL integration, evaluation and publication regression suites, and shared checks |
| A48 | Independent tree review and subsequent PR checks in the delivery workflow |

## HECA-43 publication consistency verification

The concurrency tests used an isolated PostgreSQL 16.16 database with asyncpg and migration head `009_evaluation_envelope`. Independent sessions observed the blockers through `pg_blocking_pids`. Database and task timeouts bounded the waits. The cutoff API tests used the SQLite fixtures with a controlled UTC clock. Final-flush tests also controlled the clock and used PostgreSQL for writes and independent verification.

| Acceptance | Test node and observed result |
| --- | --- |
| RA01 | The production baseline failed both dataset-wait executor cases, the final-flush executor case, the named insert case and the cross-tenant drift lock case. The expiry cases accepted publication after the deadline. The insert committed ahead of a publication that accepted the old dataset. All five assertions passed after the fix. |
| RA02 | `test_publication_checks_scim_deadline_at_api_boundary` returned 200 before expiry and 409 `EVALUATION_GATE_BLOCKED` at and after expiry. The rejection reason was `evaluation_executor_unavailable`. |
| RA03 | `test_scim_expiry_while_publication_waits_on_dataset[candidate]` observed the publisher blocked by the dataset lock before cutoff. Releasing the lock after cutoff returned 409 with `evaluation_executor_unavailable`. The independent read found the pointer at V1, with zero new receipts or waiver audits. |
| RA04 | `test_scim_expiry_while_publication_waits_on_dataset[baseline]` used distinct executors and expired only the baseline during the wait. The candidate stayed verified. HTTP 409 carried `evaluation_executor_unavailable` as the baseline reason. The pointer stayed at V1 and both increments were zero. |
| RA05 | `test_publication_expiring_at_final_flush_rolls_back_the_receipt` observed V2, one receipt and one waiver inside the transaction after flush. Advancing to the executor or envelope deadline returned 409 with `evaluation_executor_unavailable` or `evaluation_evidence_expired`, respectively. An independent session saw V1 and both increments at zero. |
| RA06 | The executor and drift tests exercised force with a publishing editor. Invalid evidence stayed blocked with no bypass audit. `test_force_rejects_incomplete_without_bypass_audit` rejected missing coverage. `test_force_outcome_and_bypass_audit_coexist` passed with one receipt and one audit anchored to the same complete evidence after a quality waiver. |
| RA07 | `test_publication_checks_scim_deadline_at_api_boundary` passed for local and valid directory executors. Missing validity, disablement, historical restriction, revoked evaluator role and foreign directory each returned 409. `test_viewer_cannot_force_publish` and `test_cross_workspace_publish_cannot_create_receipt` preserved the publish access boundary. |
| RA08 | `test_named_drift_serializes_with_sample_writes[insert]` observed the publisher waiting on a score lock and the writer waiting on the publication. Publication committed first with one receipt and zero waiver audits. After the insert committed, a retry returned 409 with a different live digest and no additional receipt. |
| RA09 | The update and delete variants observed the same commit order. Retrying after update rejected the changed digest. Retrying after delete returned `evaluation_dataset_item_unavailable`. `test_live_snapshot_insert_waits_for_publication_transaction` and `test_concurrent_publication_rechecks_the_committed_baseline` passed with observed lock waits. |
| RA10 | `test_frozen_named_dataset_ignores_unrelated_append` passed after an append to the same dataset with drift checking disabled. `test_unavailable_reader_requires_evidence_and_warn_records_reason` preserved warn and off. The legacy case in `test_invalid_evidence_blocks_force_without_receipt` stayed blocked in require mode. |
| RA11 | `test_named_drift_lock_scope_and_release` observed the other tenant's writer wait with the SHARE lock and complete after rollback on exception. The writer completed before rollback with drift checking disabled. An independent session observed V1 and zero receipts or waivers after either rollback. |
| RA12 | `test_committed_result_emits_once_and_gate_reuses_it` and `test_final_commit_failure_discards_sealed_observation` passed. The SCIM boundary test checked that each publication attempt and retry left the event count at one. The observation integration and ops suite passed. |

The PostgreSQL suite passed all 12 cases. The evaluation and publication suites passed 421 cases, including PostgreSQL tests, with two FastAPI deprecation warnings. The observation integration and ops suite passed 18 cases. Independent tree review and CI belong to the delivery workflow.
