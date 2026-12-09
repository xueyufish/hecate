# M1-T5b end-cloud handoff: long-horizon delivery reference sample

Scope: the reference sample chain for end-cloud task handoff and
long-horizon delivery, delivered for the M1-T5b slice of
`docs/refactor/enterprise-agent-platform-evolution-plan.md`. The chain runs
deterministically over the real platform assembly in
`tests/scenarios/test_m1t5b_end_cloud_handoff.py` and is registered as the
`end_cloud_handoff_reference` track in `tests/scenarios/manifest.yaml`.
The external write points at a controllable HTTP test service, so the
sample is `controlled_service_simulation` evidence of the handoff
mechanics — it certifies neither model quality nor production behavior.

## The chain

1. An external office entry — the production task REST surface served over
   TCP with `result_delivery: "rest_inbox"` — submits the reference business
   task and records its Task ID and Run ID.
2. The terminal session drops. Only the server advances the task, which
   reaches the pending-confirmation point: the field provenance guard
   demands the missing field for the drafted update version and the task
   parks in `waiting_input` with a durable `provide_input` wait. The park is
   persisted on disk — a fresh store instance over the same database reads
   the identical wait token — and survives idle reconciliation passes.
3. The terminal reconnects and supplies the missing piece (补件) through the
   `provide_input` command bound to the original wait token and expected
   revision.
4. The task continues inside the original Run — no resubmission, no second
   Run — and exactly one authorized write lands at the controllable test
   service. The earlier write attempt is preserved in the durable action
   ledger as the guard's `input_required` interception.
5. The write receipt carries the controlled test-service source and update
   id, the supplement is recorded as an input revision, and the REST result
   inbox delivers `result_ready` with the same Task/Run binding.

## Established and unverified

Established offline: the full submission-to-receipt chain over the real
Task submission, wait/park, `provide_input` continuation and REST result
inbox machinery, with the receipt's evidence source asserted and the
single-write guarantee checked against both the service and the ledger.

`unverified / 待验证`: the same chain from a real office entry (desktop
assistant, mail plug-in or portal) with authorized business samples and
real terminal connectivity loss; long-horizon wall-clock behavior over real
networks; and any write targeting a production business system instead of
the controllable test service.

Deterministic CI coverage: `python -m pytest
tests/scenarios/test_m1t5b_end_cloud_handoff.py -q`.
