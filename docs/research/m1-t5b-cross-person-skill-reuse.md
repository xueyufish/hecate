# M1-T5b cross-person Skill reuse: comparison protocol and records

Scope: the machine-readable comparison protocol for reusing a candidate
Skill across people, delivered for the M1-T5b slice of
`docs/refactor/enterprise-agent-platform-evolution-plan.md`. The protocol,
validator, record schema and summary aggregator live in
`tests/scenarios/baseline/cross_person_skill_reuse.py`; deterministic
invariants are pinned by `tests/scenarios/test_m1t5b_cross_person_skill_reuse.py`
and the committed record skeleton is
`tests/scenarios/baselines/cross_person_skill_reuse_3c5fb50a2c3b_20261208T094854312633Z_199fd2.json`.
Conclusions are limited to what the records establish; nothing here is a
production or quality certificate.

## Protocol

One versioned protocol document freezes:

- **candidate Skill versions** — each pin carries the reference type and id,
  the resolved name and a digest of exactly what the real `SkillRegistry`
  resolution returned at pinning time. Later registry edits never silently
  change the compared candidate; they produce a different pin.
- **unseen cases with difficulty bands** — at least two bands, and no case
  the subjects have seen before.
- **two arms** — `current_method` against `candidate_skill`, compared under
  frozen shared controls: same model configuration, same tools, the same
  written acceptance standard, and the same permission surface.
- **roles** — the original author plus peers who are explicitly not the
  original author; each subject works under their own authority. Every
  subject carries two de-identified references: a `role_reference` shared by
  the same-role cohort and a per-participant `authority_reference` for the
  participant's own authority. Real HR role data and permission sets never
  enter the protocol — only these digest-derived references do, so the
  frozen conditions stay machine-checkable.

Any control or case change re-keys the protocol digest, and records from
another digest — or whose role or authority reference deviates from the
frozen conditions — never enter the same summary.

## Per-subject records

Each subject/case/arm outcome records delivery quality (acceptance verdict
plus a score), manual time, and how often — with which reasons — the
subject asked the original author for help. Candidate-arm outcomes must
name the pinned skill version. Measurements that were not taken are
recorded as `unverified / 待验证` with null counts and times; they are never
zero-filled or estimated.

## Results — committed skeleton

The committed record contains every subject/case/arm slot of the offline
deterministic protocol, all explicitly `unverified`. What is established
locally: the protocol contract (roles, difficulty bands, unseen cases,
frozen controls), the record schema and its validators, the registry-backed
pinning flow, and the summary aggregation with arm separation and help
reasons. What is not: any comparison result between the arms.

## Unverified / 待验证

- delivery quality, manual time and help-request counts for non-author
  peers under both arms — needs real same-role peers working under their own
  permissions;
- the same measurements for the original author as the reference point —
  needs the author's availability;
- any efficiency or quality claim about the candidate Skill — needs the
  paired runs over authorized unseen cases under the frozen controls.

Rerun entry: `python -m tests.scenarios.baseline.cross_person_skill_reuse`.
Deterministic CI coverage: `python -m pytest
tests/scenarios/test_m1t5b_cross_person_skill_reuse.py -q`.
