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

`unverified / 待验证`: long-horizon wall-clock behavior over real
networks, and any write targeting a production business system instead of
the controllable test service. The authorized office-entry pilot on the
isolated instance is recorded in the section below; the strong-model
paired-adversarial round and the cross-person reuse comparison stay
`unverified / 待验证` in their own research notes.

## Real office-entry pilot (authorized round recorded)

The authorized pilot task (「交付 Hecate-dev 开工验证单」) was executed over
an isolated deployed instance of the real platform assembly: PostgreSQL
durable backend with the in-process dispatch worker and outbox relay, the
gateway enabled, and the real model `zai/glm-4.7-flash` behind the
instance's model gateway. The controlled receipt book was registered
through the gateway target API with brokered credentials; its
`rest_write` profile admits only the pilot test account, and every
receipt-book write path enforces the same account restriction. The frozen
agent version declares the field provenance rule that parks the delivery
for confirmation before writing.

The office entry is a dedicated pilot web page served in the isolated
environment (outside product code, reusable for later pilots). The pilot
user opened the page, logged in, submitted the task with
`result_delivery: "rest_inbox"`, and closed the terminal. The entry's own
log and the backend event stream independently place the park inside that
offline window: the field provenance guard intercepted the drafted write
with `input_required` and the task parked in `waiting_input`. On
reconnect, the same page showed the durable park; a fresh database
connection read the identical unconsumed wait; and the receipt book
counted zero writes. The user then supplied the confirmed sheet through
the page's `provide_input` path: it was recorded as an input revision, the
same Run resumed, exactly one sourced write landed at the receipt book
under the task's `run_ref`, the delivered content matched the confirmed
text verbatim, the durable ledger shows one intercepted `input_required`
action plus one landed receipt, and the inbox delivered `result_ready`
under the original Task/Run binding.

The handoff recorder derived the verdict independently from these
observations: passed, with `real_model_authorized_sample` evidence. The
redacted record is registered as the `end_cloud_handoff_real` track in
`tests/scenarios/manifest.yaml` and stored under
`tests/scenarios/baselines/`; an earlier probe round that submitted
through session APIs without a page-driven entry was superseded by this
round at review and withdrawn from the registry. Independent acceptance
matched the redacted record against the page timeline, durable events and
action ledger, controlled receipt book, and result inbox.

Limitations stay explicit: this is one pilot task on an isolated test
instance, not a production deployment. Long-horizon wall-clock behavior
over real networks and any write targeting a production business system
remain `unverified / 待验证`.

Two capability gaps are recorded rather than patched here: the agent
versioning surface cannot yet declare `field_provenance` or `rest_write`
(host-side provisioning fills the frozen snapshot; see
[Protect trusted fields](../how-to/protect-trusted-fields.md)), and the
product web frontend has no task submission page — the pilot entry is a
dedicated page outside product code.

Deterministic CI coverage: `python -m pytest
tests/scenarios/test_m1t5b_end_cloud_handoff.py -q`.
