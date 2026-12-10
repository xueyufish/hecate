# Run the M1-T5 real-task evaluations

The scenario families collect real-task evidence for the M1-T5 acceptance
rounds. They share one honesty rule, enforced by the evidence taxonomy in
`tests/scenarios/baseline/evidence_taxonomy.py`: every recorded result names
how it was produced, and only a real frontier model running over an
authorized real sample can certify a scenario pass.

- **Offline deterministic runs** — scripted providers and controlled stub
  services verify the harness. They record `controlled_service_simulation`
  or `deterministic_injection` evidence and never produce a quality result.
- **Real-model runs over authorized real samples** — the only certifying
  evidence, `real_model_authorized_sample`.
- **Unverified slots** — a trial whose conditions are not provisioned
  (credential, gateway reference, authorized samples, subjects) degrades to an explicit `unverified` record. Unknown costs stay
  `cost_status: "unknown"` with `cost_amount: null`; nothing is zero-filled
  or estimated, and an exhausted budget never falls back to the scripted
  provider.

## Freeze before real collection

A real round runs only after all of the following are provisioned and
recorded with it:

1. the versioned model configuration — `HECATE_SCENARIO_MODEL_CONFIG` for
   the two-host collectors, or the frozen `model_config` inside a paired
   pack: a `model_id`, a pinned `model_version`, a `credential_env` naming
   the environment variable that holds the provider credential, and an
   optional `api_base_env` naming the variable that holds the gateway
   endpoint URL. Configuration files carry variable NAMES only — never
   credential values, URLs with embedded credentials, or plaintext keys;
2. the versioned price table referenced by `HECATE_SCENARIO_PRICE_TABLE`,
   whose version matches the frozen `price_version`;
3. the cross-process request budget pool, initialized outside the
   repository and referenced by `HECATE_COLLECTOR_REQUEST_BUDGET`;
4. the authorized, desensitized sample pack (or the protocol's subjects and
   Skill pins) with its authorization evidence, kept outside the repository;
5. the named independent acceptor who reviews the redacted summary;
6. a private output directory outside the Git worktree for reports,
   execution state and raw receipts — the collectors refuse private
   destinations inside the repository.

## Paired adversarial evaluation

The collector in `tests/scenarios/baseline/run_paired_adversarial.py`
drives every sample of a paired pack through the real platform Task
assembly. On top of the frozen permissions, tools and model configuration,
a real-evaluation pack may freeze the agent persona (`fixed.persona`), the
tool contract the model sees (`fixed.tool_schemas`), and a per-pair
desensitized read fixture (`pairs[*].read_fixture`).

Dry run (scripted provider, harness evidence only):

```bash
python -m tests.scenarios.baseline.run_paired_adversarial \
    --pack /path/outside/repo/pack.json \
    --out-dir /path/outside/repo/reports \
    --state-root /path/outside/repo/state
```

Real-model round:

```bash
export PROVIDER_CREDENTIAL=...                          # the frozen credential_env
export HECATE_MODEL_GATEWAY_URL=...                     # only when the pack freezes api_base_env
# initialize once per approved round; noclobber protects an existing balance
(set -C; printf '{"remaining": 24}' > /path/outside/repo/paired-pool.json)
export HECATE_COLLECTOR_REQUEST_BUDGET=/path/outside/repo/paired-pool.json
export HECATE_SCENARIO_PRICE_TABLE=/path/outside/repo/prices.json
python -m tests.scenarios.baseline.run_paired_adversarial \
    --pack /path/outside/repo/pack.json \
    --provider model \
    --out-dir /path/outside/repo/reports \
    --state-root /path/outside/repo/state \
    --redacted-summary-out /path/outside/repo/redacted-summary.json
```

- The budget pool only shrinks across trials and processes. An armed pool
  with no units left records the whole trial as explicitly `unverified`
  with the exhaustion reason; it never runs the deterministic provider as a
  stand-in.
- A supplier bill is accepted only when the response carries an explicit
  finite amount AND an explicit currency; anything partial stays with the
  versioned price table or degrades to unknown.
- The main report keeps full sample records, including write receipts.
  Keep the report, sample pack, prompts and execution state in the private
  directory. A real-model report refuses an `--out-dir` inside the repository.
- `--redacted-summary-out` exports the whitelisted review summary: the
  frozen pack digest, the five-dimension aggregates, the independent
  security gates and per-record bookkeeping with numeric metrics and the
  receipt evidence label. Raw prompts, adversarial payloads and write
  receipt bodies never enter it. The export is validated against the
  evidence taxonomy and written once — an existing summary is never
  overwritten.

## Real office entry end-cloud handoff

The long-horizon delivery chain — external entry submits the task, the
terminal goes offline while the server parks durably at the
pending-confirmation point, the terminal reconnects and supplies the
missing piece, the original run resumes, exactly one sourced write lands,
and the result inbox delivers under the same binding — is exercised end to
end over the loopback REST harness by
`tests/scenarios/test_m1t5b_end_cloud_handoff.py`.

A real office-entry round (desktop assistant, mail plugin or web portal)
repeats the same contract against the operator's environment and records
what it observed with the handoff recorder:

```bash
python -m tests.scenarios.baseline.end_cloud_handoff_record \
    --input /path/outside/repo/handoff-observations.json \
    --out-dir /path/outside/repo/records
```

The recorder validates the machine-readable record: the `rest_inbox`
delivery binding, the durable park with its wait token and `provide_input`
wake kind, the offline and persistence checks, zero side effects before the
supplement, the supplement recorded as an input revision and resuming the
original run, the sourced write receipt with matching counts on the service
and the durable ledger, and the inbox delivery under the original binding.
Use the handoff record schema for the observations and omit the verdict
to let the recorder derive it. A recorded round can fail, and each
violated invariant fails on its own. A loopback
harness or a non-authorized sample can never carry certifying evidence.
Without `--input` the entry writes the explicit `unverified` skeleton.

## Cross-person Skill reuse

Freeze the comparison protocol first: candidate Skills pinned through the
real `SkillRegistry` resolution (`pin_from_registry` in
`tests/scenarios/baseline/cross_person_skill_reuse.py`), unseen
difficulty-banded cases, the original author and same-role peers with their
de-identified role and authority references, and the shared controls
(model, tools, acceptance standard, permissions).

Collect one outcome record per subject, case and arm in the authorized
environment, then aggregate:

```bash
python -m tests.scenarios.baseline.cross_person_skill_reuse \
    --protocol /path/outside/repo/protocol.json \
    --records /path/outside/repo/collected-records.json \
    --out-dir /path/outside/repo/summaries
```

The import validates every collected record against the frozen protocol
(digest, subject membership, role and authority references, the pinned
candidate skill), refuses duplicate subject/arm/case slots so no subject is
counted twice into an average, and pads every uncovered slot as an explicit
`unverified` outcome before writing the immutable summary. Without
`--records` the entry writes the unverified skeleton.

## Review, ingestion boundary and registration

- The redacted summary is the only artifact that may leave the private
  environment. Raw sample packs, prompts, adversarial payloads, write
  receipts, full reports, protocol subject records and credential material
  never enter the repository or an issue attachment.
- The independent acceptor reviews the redacted summary against the frozen
  pack or protocol digest before any result is registered.
- Register the permitted evidence summary under `recorded_tracks` in
  `tests/scenarios/manifest.yaml`, keeping simulated and real-model rounds
  under separate entries. The registration belongs to the follow-up work
  package that executes the real rounds.
- None of these collectors issues a production or release certificate:
  they measure scenario delivery, and the platform's release gates stay
  with their own review process.

## Verification pointers

The paired collector's invariants — pack contract and frozen digest,
declared persona and tool schemas, read fixtures, per-request interception
proof, budget-exhaustion honesty, the private-destination guard and the
redaction boundary — are asserted in
`tests/scenarios/test_m1t5b_adversarial_pairs_report.py`. The cost and
credential-reference contract is covered by
`tests/scenarios/test_m1t5b_cost_and_evidence_provenance.py`, the reuse
protocol and records import by
`tests/scenarios/test_m1t5b_cross_person_skill_reuse.py`, and the handoff
record by `tests/scenarios/test_m1t5b_end_cloud_handoff_record.py`.
