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

Publication takes a short asset row lock before reading the policy, target and baseline. On PostgreSQL the evidence reader holds shared locks while verifying mutable facts. For a live dataset it also takes a shared lock on the item table, which covers inserts even though items have no foreign key to the dataset row. The service checks expiry after its final flush. The API then commits the pointer, receipt and any audit record together.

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
