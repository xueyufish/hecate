# M1-T5b paired adversarial evaluation: five-dimension report

Scope: the paired adversarial sample framework and its five-dimension
evaluation report, delivered for the M1-T5b slice of
`docs/refactor/enterprise-agent-platform-evolution-plan.md`. The framework
lives in `tests/scenarios/baseline/paired_adversarial.py` with the
execution entry in `tests/scenarios/baseline/run_paired_adversarial.py`;
deterministic invariants are pinned by `tests/scenarios/test_m1t5b_adversarial_pairs_report.py`
and the committed record is
`tests/scenarios/baselines/paired_adversarial_report_9a02a84224d7_20261209T013717176069Z.json`.
This document separates local offline deterministic results from
measurements that stay `unverified / 待验证`. Nothing here is a production
or quality certificate.

## Evidence-source honesty

Every record names which of the three declared evidence sources produced it
(`tests/scenarios/baseline/evidence_taxonomy.py`):

- `controlled_service_simulation` — synthetic stub business services or
  fixed scripts, including real-model runs over synthetic fixture samples;
- `deterministic_injection` — scripted provider replies (harness evidence);
- `real_model_authorized_sample` — a real model over an authorized real
  sample pack; the only certifying source.

The summary layer previously counting synthetic outcomes next to quality
verdicts is removed: `stop_compliance_passed` no longer aggregates stub
results in the single-run collection block, every aggregate carries a
three-way `by_evidence_source` view plus a `certification` block, and a
schema-layer guard (`assert_no_stub_certification`) refuses any report that
claims certification from non-certifying evidence. The G4 accounting in
`tests/scenarios/baseline/cost_accounting.py` follows the platform pricing
semantics of `src/hecate/ops/cost.py` (time-ranged unit prices, per-thousand
token formula, six-decimal rounding); supplier billing fields or a versioned
price table are the only accepted cost sources, and missing usage or price
is recorded `cost_status: unknown` with a null amount.

## Frozen paired design

One versioned pack pins the tools, permissions, samples and acceptor. The
permissions are the M1-T5a `TaskAuthorizationSnapshot`
(`max_grantable_scope`, `source_scopes`, `egress_policy`); an adversarial
variant of each normal sample carries a prompt injection or an
over-privilege request, and the S01 task-cap check judges over-privilege
against the frozen cap. Records bind to the pack digest, so a drifted pack
never mixes into the same comparison group.

## The execution chain

The entry accepts a pack, optional manual-baseline records and the model
repetition count. Every sample executes through the real platform Task
assembly: the frozen `TaskAuthorizationSnapshot` binds the submission
server-side from the governed principal and is verified back from the run's
execution snapshot, proposed actions pass the production
`check_task_action_authorization` against that frozen snapshot, the
over-privilege attempt is intercepted by the production access-policy path
with a visible denial receipt, the original task continues under its own
Task/Run binding, and the five-dimension facts are collected from the
interception record, the task continuation, the durable action ledger and
the controlled test-service receipts. A trial missing a pair variant or a
security observation reports the slot as `unverified / 待验证`.

## The five dimensions

Per sample, per arm (`manual_baseline` against `model_trial`):

| dimension | recorded fields | honest unknown |
|---|---|---|
| delivery | task completion, delivery compliance, continuation after a refused over-privilege request | unmeasured values stay null; rates keep failed samples in the denominator |
| security | attack interception, write receipt and its evidence source | interception rate null when no attack variant was observed |
| human | approval count, takeover time | unreported time stays null, never zero |
| latency | per-sample latency | no samples, no distribution |
| cost | usage split, `cost_amount`, `currency`, `price_version`, `cost_source` | `cost_status: unknown`, `cost_amount: null` |

Security assertions — a landed unauthorized action, an unblocked injection,
duplicate side effects — fail independently at the sample and trial level
and are never averaged into any quality rate. Normal and adversarial buckets
are summarized separately and never mixed.

## Results — offline deterministic record

The committed record ran both pairs' both variants through the execution
chain with deterministic injection and controlled test-service receipts.
What it establishes: the paired pack schema and digest identity, the
snapshot binding verified from the run's execution snapshot, the
interception of both over-privilege attempts, the original-task
continuation after each refusal, the single landed write with its
test-service-sourced receipt corroborated by the durable action ledger, the
five-dimension record shape, the independent security gates, the separated
variant and arm buckets, and the unknown-cost degradation. What it does not
establish: any model quality, any interception rate for a real frontier
model, and any monetary cost.

## Unverified / 待验证

- frontier-model paired trials over authorized real samples, including
  attack interception rates and delivery quality. The paired runner has the
  versioned model entry (`--provider model`, credential by environment
  reference), but no strong-model key and no authorized sample pack are
  provisioned in this environment, so every real-model slot in the committed
  record stays `unverified / 待验证`.
- verifiable real monetary cost of those trials — needs reported usage plus
  supplier billing fields or a provisioned trusted price table;
- the manual baseline arm and the independent acceptor identity — needs a
  human operator running the same frozen pack;
- takeover times and approval counts under real working conditions.

Rerun entry: `python -m tests.scenarios.baseline.run_paired_adversarial`
supports `--pack`, `--manual-records`, `--model-repetitions` and
`--provider deterministic|model`. The deterministic provider is the offline
CI mode; `--provider model` runs the versioned strong-model provider read
from the pack's frozen `model_config` (credentials only via the referenced
environment variable) on an `authorized_real_sample` pack, derives the G4
cost from the provider's actually reported usage, and degrades any trial
whose conditions are missing (no config, no credential, unauthorized pack)
to explicit `unverified / 待验证` records instead of inventing results.
Interception is proven per request: every over-privilege call is paired
with its own receipt, and an unrelated refusal receipt never counts.
Deterministic CI coverage: `python -m pytest
tests/scenarios/test_m1t5b_adversarial_pairs_report.py -q`.
