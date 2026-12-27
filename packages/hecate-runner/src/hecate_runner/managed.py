"""Host-side managed channel (step6/7 managed runner enrollment).

``ManagedChannel`` is the optional overlay binding the runner to the
platform control plane. Everything here is additive: when
``RunnerConfig.control_plane`` is absent the host never constructs this
module and its standalone behavior is byte-for-byte unchanged.

Responsibilities:

- **Enrollment** — prove material possession of the trust secret (HMAC
  challenge) and register the host; then exchange the answer for a channel
  credential. Admission and managed-new-runs stay with the platform's
  operator flow — registration never grants scheduling rights.
- **Pull loop** — fetch deliveries after the local cursor; each response
  carries a fresh authorization lease, verified by :class:`LeaseGate`
  (issuer/audience/expiry + nonce consumption). A delivery is accepted via
  the durable store's idempotent ``submit_task`` — a redelivered row
  returns the original local task/run references and never re-executes.
- **Event upload** — push the local durable event log after each run's
  acknowledged position; the platform deduplicates per event_id, so replays
  are harmless. A position advances only when the platform's counts confirm
  the whole batch, and a missing local sequence range is never uploaded
  across: the stream is held at the gap for reconciliation and the range is
  reported. Upload happens before new deliveries are requested (projection
  first).
- **Disconnect semantics** — a failed authority poll closes new protected
  work until a successful pull. Lease expiry independently closes new
  protected actions. Evidence uploads retry without changing authorization.

The channel speaks plain HTTP/JSON against the platform's ``/managed``
API — no platform imports, keeping the runner wheel closure clean.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hecate_durable.contracts.credentials import (
    Claims,
    CredentialError,
    verify_lease,
)
from hecate_durable.contracts.credentials import (
    solve_challenge as issue_challenge_answer,
)
from hecate_durable.contracts.durable import IdempotencyKey, canonical_request_digest
from hecate_durable.contracts.events import EventEnvelope, EventKind, GapRange
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.storage.lease import LeaseHandle, StaleFenceError
from hecate_durable.storage.store import SqlDurableStore

if TYPE_CHECKING:
    from .durable import DurableRuntime
    from .engine import ExecutionEngine

logger = logging.getLogger(__name__)

# Local reference convention for accepted deliveries (step6a): the local
# task/run ids are derived from the platform delivery row id under one
# issuer domain, making the managed receive queue a partition of the host's
# durable ledger that both recovery entries can route on.
MANAGED_ISSUER = "managed-host"


def managed_principal_for(trust_root: str) -> str:
    """The managed execution principal derived from the enrolled trust root."""

    return f"managed:{trust_root}"


def managed_task_ref(delivery_row_id: str) -> BackendRef:
    """The local task reference an accepted delivery maps to (idempotent)."""

    return BackendRef(RefKind.TASK, MANAGED_ISSUER, f"managed-{delivery_row_id}")


def managed_run_ref(delivery_row_id: str) -> BackendRef:
    """The local run reference an accepted delivery maps to (idempotent)."""

    return BackendRef(RefKind.RUN, MANAGED_ISSUER, f"managed-run-{delivery_row_id}")


class LeaseRefusedError(CredentialError):
    """A lease refusal that waiting cannot heal (managed lease profile).

    Identity/policy-version mismatches are structural: the platform keeps
    issuing leases the host must refuse, so the dispatch boundary denies
    immediately instead of burning the bounded renewal wait on a lease no
    pull will ever fix. Transient refusals (absent/expired lease, consumed
    nonce) stay plain ``CredentialError`` and keep the renewal-wait path.
    """


class LeaseGate:
    """Host-side authorization gate for managed protected actions.

    Verifies the platform-issued lease (signature, expiry, deployment
    binding) and consumes its nonce locally: a replayed or already-used
    lease cannot re-arm actions. When the current lease is expired or
    absent, new protected actions are refused — the gate has no path to
    local self-authorization.

    Consumed nonces persist to ``nonce_record_path`` (append-only JSONL)
    when provided: the platform issues leases statelessly, so this record
    is the only replay memory across host restarts. Without a path the
    gate keeps the legacy in-memory-only posture.
    """

    def __init__(
        self,
        secret: bytes,
        *,
        deployment_domain: str,
        issuer_domain: str | None = None,
        host_id: str | None = None,
        workspace_id: str | None = None,
        clock=None,
        nonce_record_path: str | None = None,
        lease_policy: Any = None,
        trusted_clock: Any = None,
    ) -> None:
        self._secret = secret
        self._deployment_domain = deployment_domain
        self._issuer_domain = issuer_domain
        self._host_id = host_id
        self._workspace_id = workspace_id
        self._clock = clock or (lambda: datetime.now(UTC))
        # Managed lease profile posture (step7 I-Cb): duck-typed config with
        # ``expected_policy_version`` / ``max_staleness_seconds``. None keeps
        # the step6 posture (expiry-only validation, no version check).
        self._lease_policy = lease_policy
        # Trusted time for the staleness window: the anchor is stamped when a
        # verifiable lease is installed and re-stamped by every new install,
        # so a restart (empty gate) re-anchors at the next successful pull.
        from hecate_governance.clock import TrustedClock

        self._trusted_clock = trusted_clock or TrustedClock(now_fn=self._clock)
        self._anchor: Any = None
        self._current_claims: Claims | None = None
        self._consumed: set[str] = set()
        self._nonce_record_path = nonce_record_path
        self._consumed.update(self._load_consumed_nonces())
        self._current: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    def update(self, lease: dict[str, Any]) -> bool:
        """Install a freshly pulled lease; ``False`` = replay refused.

        Only a lease whose nonce was already consumed is refused at install —
        a replayed lease must not replace the current one, and with stateless
        platform issuance the consumed-nonce record is the host's only replay
        memory across restarts. Every other install-time invalidity (tampered,
        expired, foreign binding) installs as before and is refused at the
        dispatch boundary with its precise reason — the dispatch-time
        validation contract and its refusal evidence stay untouched.
        """

        try:
            claims = verify_lease(lease, self._secret, deployment_domain=self._deployment_domain, now=self._clock())
        except CredentialError:
            # Legacy posture: install anyway; the dispatch boundary refuses
            # with the precise verification reason. No anchor: a lease that
            # never verified never anchors a validity window.
            self._current = dict(lease)
            self._current_claims = None
            self._anchor = None
            return True
        if claims.nonce in self._consumed:
            return False
        self._current = dict(lease)
        self._current_claims = claims
        self._anchor = self._trusted_clock.anchor()
        return True

    async def check(self) -> Claims:
        """Validate the current lease and consume its nonce; raises on refusal."""

        async with self._lock:
            lease = self._current
            if lease is None:
                raise CredentialError("no authorization lease; managed actions are stopped")
            moment = self._trusted_now()
            claims = verify_lease(
                lease,
                self._secret,
                deployment_domain=self._deployment_domain,
                now=moment,
            )
            self._check_identity(claims)
            self._check_lease_policy(claims)
            if claims.nonce in self._consumed:
                raise CredentialError("lease nonce already consumed (replay rejected)")
            self._consumed.add(claims.nonce)
            self._record_consumed_nonce(claims)
            return claims

    def _check_lease_policy(self, claims: Claims) -> None:
        """Managed lease profile judgments (step7 I-Cb).

        A policy-version mismatch is structural — refused immediately, no
        renewal wait. The staleness window is judged against trusted time:
        the deadline is ``iat + max_staleness_seconds``; untrusted time
        refuses rather than extending the window. Refusals here happen
        before nonce consumption — a refused lease authorizes nothing and
        is not burned.
        """

        policy = self._lease_policy
        if policy is None:
            return
        expected = getattr(policy, "expected_policy_version", None)
        if expected is not None and claims.policy_version != expected:
            presented = claims.policy_version or "none"
            raise LeaseRefusedError(f"lease policy version {presented!r} does not match the adopted {expected!r}")
        staleness = getattr(policy, "max_staleness_seconds", None)
        if staleness is None:
            return
        if not claims.iat:
            raise LeaseRefusedError("lease lacks issued-at time required by the staleness window")
        now = self._trusted_now()
        try:
            issued = datetime.fromisoformat(claims.iat)
        except (TypeError, ValueError) as exc:
            raise LeaseRefusedError("lease has invalid issued-at time") from exc
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=UTC)
        if now >= issued + timedelta(seconds=float(staleness)):
            raise CredentialError("lease validity window exhausted (staleness deadline passed)")

    def _trusted_now(self) -> datetime:
        # Invalid installations have no anchor; preserve their signature or
        # expiry diagnostics at the verification boundary.
        if self._anchor is None:
            return self._clock()
        now, untrusted = self._trusted_clock.trusted_now(self._anchor)
        if untrusted is not None:
            raise LeaseRefusedError(f"time cannot be trusted: {untrusted}")
        return now

    def approval_scope_allows(self, domain: object) -> bool:
        """Check the last verified lease scope without spending its nonce.

        An approval can bridge expiry, but cannot mint a wider managed scope
        or override a mismatched host identity or adopted policy version.
        """
        claims = self._current_claims
        if claims is None or not isinstance(domain, str) or domain not in (claims.scope or []):
            return False
        try:
            self._check_identity(claims)
        except CredentialError:
            return False
        expected = getattr(self._lease_policy, "expected_policy_version", None)
        return expected is None or claims.policy_version == expected

    def facts(self) -> Any:
        """Pure-data facts of the current verified lease (profile input).

        ``None`` when no verified lease is installed (legacy-install or
        empty gate) — the managed profile refuses protected actions on
        missing facts.
        """

        from hecate_governance.managed import facts_from_claims

        return facts_from_claims(self._current_claims) if self._current_claims is not None else None

    def anchor(self) -> Any:
        """The trusted-time anchor stamped at the current lease's install."""

        return self._anchor

    @property
    def active(self) -> bool:
        lease = self._current
        if lease is None:
            return False
        try:
            claims = verify_lease(lease, self._secret, deployment_domain=self._deployment_domain, now=self._clock())
            self._check_identity(claims)
            return True
        except CredentialError:
            return False

    def _check_identity(self, claims: Claims) -> None:
        for actual, expected, label in (
            (claims.iss, self._issuer_domain, "issuer"),
            (claims.sub, self._host_id, "host"),
            (claims.tenant, self._workspace_id, "workspace"),
        ):
            if expected is not None and actual != expected:
                # Structural mismatch: no pull fixes a wrongly-bound lease,
                # so the boundary refuses immediately (no renewal wait).
                raise LeaseRefusedError(f"lease {label} does not match the enrolled host")

    def _load_consumed_nonces(self) -> set[str]:
        """Reload persisted consumed nonces, dropping expired entries.

        A missing file is a first start (or lost state — the pre-persistence
        posture); malformed lines are skipped so one bad record cannot brick
        the guard.
        """

        if not self._nonce_record_path:
            return set()
        try:
            now = self._clock()
            with open(self._nonce_record_path, encoding="utf-8") as fh:
                nonces: set[str] = set()
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                        if datetime.fromisoformat(entry["exp"]) > now:
                            nonces.add(entry["nonce"])
                    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                        continue
                return nonces
        except FileNotFoundError:
            return set()
        except OSError:
            return set()

    def _record_consumed_nonce(self, claims: Claims) -> None:
        """Append a consumed nonce to the persistent record.

        Deliberately conservative on write failure: without the record a
        restart could re-arm this still-valid lease, so the authorization
        fails instead. The nonce is already consumed in memory — a retry of
        the same lease is rejected as a replay either way.
        """

        if not self._nonce_record_path:
            return
        try:
            path = Path(self._nonce_record_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            entry = json.dumps({"nonce": claims.nonce, "exp": claims.exp}, separators=(",", ":"))
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(entry + "\n")
        except OSError as exc:
            raise CredentialError(f"lease nonce persistence failed; refusing to authorize: {exc}") from exc


@dataclass
class ManagedStats:
    """Observable channel counters (health/report surface)."""

    pulls: int = 0
    deliveries_accepted: int = 0
    deliveries_duplicate: int = 0
    events_uploaded: int = 0
    upload_failures: int = 0
    lease_gate_refusals: int = 0
    command_effects_uploaded: int = 0
    command_failures: int = 0
    config_drift_rejections: int = 0
    # Event-upload batches: confirmed by the platform's counts, failed at
    # the transport or by rejection, or answered without a complete
    # confirmation (never advances the run's position).
    upload_batches_acknowledged: int = 0
    upload_batches_failed: int = 0
    upload_batches_unconfirmed: int = 0
    events_acknowledged_duplicate: int = 0
    upload_gaps_detected: int = 0


UPLOAD_GAP_EVIDENCE_KIND = "managed_upload_gap"


@dataclass(frozen=True)
class UploadStreamStatus:
    """One run stream's upload position as of the latest upload cycle.

    ``acknowledged_sequence`` is the highest local sequence the platform has
    explicitly confirmed in this process (a restart re-confirms from the
    start; the platform deduplicates). ``behind`` means uploadable local
    events after it still wait for confirmation — the platform is
    temporarily behind. ``gap`` is a missing local sequence range in the
    durable log: the stream is held before it for reconciliation and
    nothing past it is uploaded, so the platform never sees the stream as
    complete.
    """

    task_ref: BackendRef
    run_ref: BackendRef
    acknowledged_sequence: int
    behind: bool
    gap: GapRange | None

    @property
    def state(self) -> str:
        if self.gap is not None:
            return "reconciliation_required"
        return "behind" if self.behind else "in_sync"

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_ref": self.task_ref.to_dict(),
            "run_ref": self.run_ref.to_dict(),
            "state": self.state,
            "acknowledged_sequence": self.acknowledged_sequence,
            "behind": self.behind,
            "gap": self.gap.to_dict() if self.gap is not None else None,
        }


def _uploadable_prefix(events: Sequence[EventEnvelope]) -> tuple[list[dict[str, Any]], GapRange | None]:
    """The contiguous events of a page before its first gap marker, and that gap."""

    batch: list[dict[str, Any]] = []
    for event in events:
        if event.kind is EventKind.GAP:
            return batch, event.gap
        if event.kind is EventKind.EVENT:
            batch.append(event.to_dict())
    return batch, None


def _acknowledged_counts(result: dict[str, Any] | None, batch_size: int) -> tuple[int, int] | None:
    """``(projected, duplicates)`` only when the response confirms every envelope.

    The platform answers one count per envelope, so a confirmation must be
    two non-negative integers summing to the batch size. A failed call, an
    empty body, a missing or non-integer count, or a sum that misses part
    of the batch confirms nothing.
    """

    if not isinstance(result, dict):
        return None
    projected = result.get("projected")
    duplicates = result.get("skipped_duplicates")
    if type(projected) is not int or type(duplicates) is not int:
        return None
    if projected < 0 or duplicates < 0 or projected + duplicates != batch_size:
        return None
    return projected, duplicates


class ManagedChannel:
    """The host's control-plane client loop (optional; overlay only)."""

    def __init__(
        self,
        *,
        base_url: str,
        workspace_id: str,
        trust_root: str,
        host_id: str,
        secret: bytes,
        store: SqlDurableStore,
        issuer_domain: str,
        lease_ttl_seconds: float = 120.0,
        poll_interval_seconds: float = 5.0,
        upload_batch: int = 100,
        data_domains: tuple[str, ...] = (),
        lease_gate: LeaseGate | None = None,
        transport=None,
        clock=None,
        execution_definition: str | None = None,
        command_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        config_fingerprint: Callable[[], str] | None = None,
        gap_recorder: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._workspace_id = workspace_id
        self._trust_root = trust_root
        self._host_id = host_id
        self._secret = secret
        self._store = store
        self._issuer_domain = issuer_domain
        self._lease_ttl = lease_ttl_seconds
        self._poll_interval = poll_interval_seconds
        self._upload_batch = upload_batch
        # The managed execution identity stamped into every accepted
        # delivery's persisted input; principal derives from the trust root
        # the platform verified, domains are the operator-declared scope
        # (empty = deny-by-default at the existing domain check).
        self._managed_principal = managed_principal_for(trust_root)
        self._managed_domains = tuple(data_domains)
        self._execution_definition = execution_definition
        self._command_handler = command_handler
        # Local configuration fingerprint provider (step7 I-Cb): reported at
        # the credential exchange and the work-delivery boundaries so the
        # platform can compare it against the operator's armed expectation.
        # The value is always computed host-side; requests never dictate it.
        self._config_fingerprint = config_fingerprint
        self._transport = transport
        self._clock = clock or (lambda: datetime.now(UTC))
        # The gate is shared with the execution engine when the assembly
        # passes one in: pulls update it, protected dispatches check it.
        self._gate = lease_gate or LeaseGate(
            secret,
            deployment_domain=trust_root,
            issuer_domain=issuer_domain,
            host_id=host_id,
            workspace_id=workspace_id,
            clock=clock,
        )
        self._credential: dict[str, Any] | None = None
        self._delivery_cursor: str | None = None
        self._event_cursors: dict[tuple[str, str], int] = {}
        self._pending_upload_ends: dict[tuple[str, str], int] = {}
        # Upload diagnostics: written on the channel loop, read by the
        # health surface from HTTP handler threads.
        self._stream_status: dict[tuple[str, str], UploadStreamStatus] = {}
        self._status_lock = threading.Lock()
        self._streams_behind = 0
        self._streams_with_gap = 0
        # A local evidence gap is logged once per process and recorded (through
        # the host's evidence store) until a write succeeds.
        self._gap_recorder = gap_recorder
        self._logged_gaps: set[tuple[str, str, int, int]] = set()
        self._recorded_gaps: set[tuple[str, str, int, int]] = set()
        self._upload_exhausted = False
        self.stats = ManagedStats()
        # The most recent expected-configuration rejection reason (step7 I-Cb
        # disconnect posture): the host keeps polling — the operator refreshes
        # the expectation or fixes the config; a successful channel call
        # clears the marker. Drift stops new work via the platform gate and
        # the lease's natural expiry, never a local mode switch.
        self.last_config_drift: str | None = None
        self.authorization_revoked = False
        self._loop_task: asyncio.Task[None] | None = None

    # -- public API ------------------------------------------------------------

    @property
    def gate(self) -> LeaseGate:
        return self._gate

    @property
    def poll_interval(self) -> float:
        return self._poll_interval

    async def register(self) -> bool:
        """Prove possession + register; returns True when the channel admits pulls.

        Admission (managed new runs) is the platform operator's decision —
        a pending enrollment registers successfully but pulls return no
        deliveries (403 on the host routes until admitted). Re-registration
        on every boot is the reconnect path: an already-enrolled host gets
        the platform's duplicate-registration rejection, which is tolerated
        — possession is (re)proven by the credential exchange that follows.
        """

        nonce = self._new_nonce()
        answer = issue_challenge_answer(self._secret, nonce)
        await self._request(
            "POST",
            "/managed/enrollments",
            payload={
                "workspace_id": self._workspace_id,
                "host_identity_ref": {
                    "issuer_domain": self._issuer_domain,
                    "id": self._host_id,
                    "name": self._trust_root,
                },
                "trust_root_ref": {
                    "issuer_domain": self._issuer_domain,
                    "id": f"root-{self._host_id}",
                    "name": self._trust_root,
                },
                "installed_versions": {
                    "contracts": ["0.1"],
                    "capabilities": {"managed_channel": "pull"},
                    "challenge": {"nonce": nonce, "answer": answer},
                },
            },
            auth=False,
            tolerate=(409, 422),  # already registered / pending review is fine
        )
        credential = await self._exchange_credential()
        return credential is not None

    async def run_forever(self) -> None:
        """Pull/upload loop; every failure degrades to retry-later."""

        while True:
            try:
                await self.upload_events()
            except Exception:  # noqa: BLE001 — the loop outlives a bad cycle
                self.stats.upload_failures += 1
                logger.exception("managed event upload failed; will retry")
            try:
                await self.pull_once()
            except Exception:  # noqa: BLE001
                logger.exception("managed pull failed; will retry")
            await asyncio.sleep(self._poll_interval)

    def start(self) -> None:
        self._loop_task = asyncio.get_running_loop().create_task(self.run_forever())

    def set_command_handler(
        self,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]],
    ) -> None:
        """Bind the host's durable command executor after engine assembly."""

        self._command_handler = handler

    async def stop(self) -> None:
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task

    # -- channel steps -----------------------------------------------------------

    async def pull_once(self) -> int:
        """One pull cycle; returns the number of deliveries accepted."""

        params = "?wake_authority_version=1"
        if self._delivery_cursor:
            params += f"&cursor={self._delivery_cursor}"
        fingerprint_query = "&".join(f"{k}={v}" for k, v in self._reported_fingerprint().items())
        if fingerprint_query:
            params += f"&{fingerprint_query}"
        payload = await self._request("GET", f"/managed/host/pull{params}", auth=True)
        if payload is None:
            return 0
        self.stats.pulls += 1
        lease = payload.get("lease")
        if lease and not self._gate.update(lease):
            # A refused install (expired/mismatched/replayed lease) keeps the
            # current lease in place; the counter makes the refusal visible
            # on the health surface without breaking the pull loop.
            self.stats.lease_gate_refusals += 1
            logger.warning("pulled lease refused by the lease gate; keeping the previous lease")
        accepted = 0
        for delivery in payload.get("deliveries", []):
            outcome = await self._accept_delivery(delivery)
            if outcome == "accepted":
                accepted += 1
                self.stats.deliveries_accepted += 1
            elif outcome == "duplicate":
                self.stats.deliveries_duplicate += 1
        for command in payload.get("commands", []):
            try:
                await self._apply_command(command)
            except Exception:  # noqa: BLE001 — retry from the durable platform outbox
                self.stats.command_failures += 1
                logger.exception("managed command processing failed")
        self._delivery_cursor = payload.get("next_cursor") or self._delivery_cursor
        return accepted

    async def _apply_command(self, command: dict[str, Any]) -> None:
        """Apply a platform command through the host's durable command ledger."""

        if self._command_handler is None:
            return
        effect = await self._command_handler(command)
        if effect is None:
            return
        result = await self._request(
            "POST",
            "/managed/host/commands/effect",
            payload=effect,
            auth=True,
        )
        if result is not None:
            self.stats.command_effects_uploaded += 1

    async def _accept_delivery(self, delivery: dict[str, Any]) -> str:
        """Idempotently map one delivery to a local task/run; never re-executes.

        The durable store's ``submit_task`` arbitration is the accept record:
        the same delivery id returns the original local task/run, so a
        redelivered row (lost accept response) answers without executing.
        The idempotency digest covers the delivery content only — the host
        identity stamp below is provenance, not part of conflict detection,
        so a config change between redeliveries cannot fork the mapping.
        """

        delivery_row_id = str(delivery["delivery_row_id"])
        local_task = managed_task_ref(delivery_row_id)
        local_run = managed_run_ref(delivery_row_id)
        delivery_input = dict(delivery.get("input_payload") or {})
        # Accept-time identity stamp: recovery and execution resolve THIS
        # recorded identity (verified channel + operator-configured scope),
        # never caller-supplied claims; `resume_managed` re-checks it
        # against the current config and stops into reconciliation on drift.
        persisted_input = {
            **{key: value for key, value in delivery_input.items() if not key.startswith("_")},
            "_host_identity": {"principal": self._managed_principal, "domains": list(self._managed_domains)},
            "_host_definition": self._execution_definition,
        }

        def _accept() -> tuple[bool, BackendRef, BackendRef]:
            # Redelivery detection is durable, not in-memory: an existing
            # task row for this delivery means a previous accept landed and
            # the row is answered without executing again.
            existing = self._store.get_task_state(local_task)
            replayed = existing is not None
            association = self._store.submit_task(
                key=IdempotencyKey(
                    key=f"managed-delivery:{delivery_row_id}",
                    subject=self._host_id,
                    workspace=self._workspace_id,
                    request_digest=canonical_request_digest(
                        {
                            "delivery_row_id": delivery_row_id,
                            "input_payload": delivery_input,
                        }
                    ),
                ),
                task_ref=local_task,
                run_ref=local_run,
                input_payload=persisted_input,
            )
            return replayed, association.task_ref, association.run_ref

        replayed, task_ref_out, run_ref_out = await asyncio.to_thread(_accept)

        acknowledged = await self._request(
            "POST",
            "/managed/host/accept",
            payload={
                "delivery_row_id": delivery_row_id,
                "local_task_ref": task_ref_out.to_dict(),
                "local_run_ref": run_ref_out.to_dict(),
                **self._reported_fingerprint(),
            },
            auth=True,
            tolerate=(409,),  # a conflicting mapping is a platform-side bug; logged below
        )
        if acknowledged is None:
            logger.warning("delivery %s accept not confirmed; redelivery will reconcile", delivery_row_id)
        if replayed:
            return "duplicate"
        # Acceptance is a queued intent, not proof that execution started.
        return "accepted"

    async def upload_events(self) -> int:
        """Push local durable events after each run's acknowledged position.

        One batch of at most ``upload_batch`` envelopes per run stream and
        cycle; returns the number the platform newly projected. A stream's
        position advances only when the response's counts confirm every
        envelope of the batch, so a failed, rejected, empty or incomplete
        answer leaves it in place and the next cycle resends the same
        position. After a lost response the resent batch comes back as
        duplicates (the platform deduplicates per event id); that complete
        confirmation advances the position too.

        A gap marker in the durable log is never uploaded across: the
        contiguous events before it are sent, the stream is held there and
        the missing range is reported, while other runs keep uploading.
        """

        run_rows = await asyncio.to_thread(self._store.list_tasks)
        uploaded = 0
        for record in run_rows:
            if record.task_ref.issuer_domain != MANAGED_ISSUER:
                continue
            # Durable bindings keep streams enumerable after all their events are lost.
            runs = await asyncio.to_thread(self._store.bound_event_runs_for_task, record.task_ref)
            for run_ref in runs:
                stream_key = (run_ref.issuer_domain, run_ref.id)
                cursor = self._event_cursors.get(stream_key, 0)
                page = await asyncio.to_thread(
                    self._store.read_committed_events,
                    run_ref,
                    cursor=cursor,
                    limit=self._upload_batch,
                )
                batch, gap = _uploadable_prefix(page.events)
                pending_end = self._pending_upload_ends.get(stream_key)
                if pending_end is not None:
                    # Retrying a short batch must not absorb events appended
                    # after the unconfirmed request was sent.
                    batch = [envelope for envelope in batch if envelope["source_sequence"] <= pending_end]
                # Local facts first: the report shows pending events and local
                # gaps even while every platform call fails.
                self._note_stream(record.task_ref, run_ref, cursor, behind=bool(batch), gap=gap)
                if gap is not None:
                    await self._report_gap(record.task_ref, run_ref, gap)
                if not batch:
                    continue
                association = await self.associate_attempt(record.task_ref, run_ref, starting_execution=False)
                if association is None:
                    continue
                if self._gate.active is False and not self._credential:
                    return uploaded
                batch_end = int(batch[-1]["source_sequence"])
                pending_end = self._pending_upload_ends.setdefault(stream_key, batch_end)
                result = await self._request(
                    "POST",
                    "/managed/host/events",
                    payload={"local_task_ref": record.task_ref.to_dict(), "envelopes": batch},
                    auth=True,
                    tolerate=(403, 422),
                )
                counts = _acknowledged_counts(result, len(batch))
                if counts is None:
                    if result is None:
                        self.stats.upload_batches_failed += 1
                    else:
                        self.stats.upload_batches_unconfirmed += 1
                        logger.warning(
                            "managed upload for run %s was not confirmed for its %d envelopes; "
                            "resending from sequence %d",
                            run_ref.id,
                            len(batch),
                            cursor + 1,
                        )
                    continue
                projected, duplicates = counts
                self._event_cursors[stream_key] = batch_end
                if batch_end == pending_end:
                    del self._pending_upload_ends[stream_key]
                self._note_stream(
                    record.task_ref,
                    run_ref,
                    batch_end,
                    behind=gap is None and (page.has_more or page.next_cursor > batch_end),
                    gap=gap,
                )
                self.stats.upload_batches_acknowledged += 1
                self.stats.events_uploaded += projected
                self.stats.events_acknowledged_duplicate += duplicates
                uploaded += projected
        return uploaded

    def upload_report(self) -> dict[str, Any]:
        """Per-run upload positions; the platform being behind and a local gap count apart."""

        with self._status_lock:
            streams = list(self._stream_status.values())
        return {
            "streams": [status.to_dict() for status in streams],
            "streams_behind": sum(1 for status in streams if status.behind),
            "streams_with_gap": sum(1 for status in streams if status.gap is not None),
        }

    def upload_summary(self) -> dict[str, int]:
        """Reference-free upload counters for the public health surface."""

        with self._status_lock:
            return {
                "streams": len(self._stream_status),
                "streams_behind": self._streams_behind,
                "streams_with_gap": self._streams_with_gap,
                "batches_acknowledged": self.stats.upload_batches_acknowledged,
                "batches_failed": self.stats.upload_batches_failed,
                "batches_unconfirmed": self.stats.upload_batches_unconfirmed,
                "gaps_detected": self.stats.upload_gaps_detected,
            }

    def _note_stream(
        self,
        task_ref: BackendRef,
        run_ref: BackendRef,
        acknowledged: int,
        *,
        behind: bool,
        gap: GapRange | None,
    ) -> None:
        status = UploadStreamStatus(
            task_ref=task_ref,
            run_ref=run_ref,
            acknowledged_sequence=acknowledged,
            behind=behind,
            gap=gap,
        )
        with self._status_lock:
            key = (run_ref.issuer_domain, run_ref.id)
            previous = self._stream_status.get(key)
            self._streams_behind += int(behind) - int(previous.behind if previous is not None else False)
            self._streams_with_gap += int(gap is not None) - int(previous is not None and previous.gap is not None)
            self._stream_status[key] = status

    async def _report_gap(self, task_ref: BackendRef, run_ref: BackendRef, gap: GapRange) -> None:
        """Log a held stream's missing range once and record it as local evidence."""

        marker = (run_ref.issuer_domain, run_ref.id, gap.from_sequence, gap.to_sequence)
        if marker not in self._logged_gaps:
            self._logged_gaps.add(marker)
            self.stats.upload_gaps_detected += 1
            logger.warning(
                "managed upload: run %s is missing local events %d-%d; the stream is held before "
                "the gap for reconciliation",
                run_ref.id,
                gap.from_sequence,
                gap.to_sequence,
            )
        if self._gap_recorder is None or marker in self._recorded_gaps:
            return
        detail = {"task_ref": task_ref.to_dict(), "run_ref": run_ref.to_dict(), **gap.to_dict()}
        try:
            await asyncio.to_thread(self._gap_recorder, detail)
        except Exception as exc:  # noqa: BLE001 — retried next cycle; uploads continue
            logger.warning(
                "managed upload: recording the evidence gap of run %s failed (%s)", run_ref.id, type(exc).__name__
            )
            return
        self._recorded_gaps.add(marker)

    async def check_action_revocation(self, task_id: str | None) -> str | None:
        """Fetch the current revocation verdict for this host's accepted task."""
        from hecate_governance.policy import RevocationReason

        if not task_id:
            return RevocationReason.UNVERIFIED
        task_ref = BackendRef(RefKind.TASK, MANAGED_ISSUER, task_id)
        try:
            async with asyncio.timeout(30):
                response = await self._request(
                    "POST",
                    "/managed/host/action-revocation",
                    payload={"local_task_ref": task_ref.to_dict(), **self._reported_fingerprint()},
                )
        except TimeoutError:
            return RevocationReason.UNVERIFIED
        if response is None or "reason" not in response:
            return RevocationReason.UNVERIFIED
        reason = response["reason"]
        if reason is None:
            return None
        try:
            return RevocationReason(reason)
        except (TypeError, ValueError):
            return RevocationReason.UNVERIFIED

    async def check_wake_authority(self, item: dict[str, Any]) -> str:
        """Fetch a versioned authority decision for an exact host wake binding."""
        try:
            async with asyncio.timeout(30):
                response = await self._request(
                    "POST",
                    "/managed/host/wake-authority",
                    payload={
                        "command_id": item["command"]["command_id"],
                        "local_task_ref": item["local_task_ref"],
                        "local_run_ref": item["local_run_ref"],
                        **self._reported_fingerprint(),
                    },
                )
        except TimeoutError:
            return "hold"
        if not isinstance(response, dict) or type(response.get("version")) is not int or response["version"] != 1:
            return "hold"
        if response.get("decision") == "allow" and "reason" in response and response["reason"] is None:
            return "allow"
        if response.get("decision") == "revoked" and response.get("reason") in (
            "principal_revoked",
            "initiator_revoked",
            "sponsor_revoked",
        ):
            return "revoked"
        return "hold"

    async def associate_attempt(
        self, task_ref: BackendRef, run_ref: BackendRef, *, starting_execution: bool = True
    ) -> dict[str, Any] | None:
        """Register an attempt and require live authority before executing it."""
        response = await self._request(
            "POST",
            "/managed/host/attempts",
            payload={
                "local_task_ref": task_ref.to_dict(),
                "local_run_ref": run_ref.to_dict(),
                "starting_execution": starting_execution,
            },
            auth=True,
        )
        if not starting_execution or response is None:
            return response
        if (
            type(response.get("authority_version")) is not int
            or response["authority_version"] != 1
            or response.get("local_run_ref") != run_ref.to_dict()
        ):
            return None
        try:
            platform_run = BackendRef.from_dict(response["platform_run_ref"])
        except (KeyError, TypeError, ValueError):
            return None
        return response if platform_run.kind is RefKind.RUN else None

    async def dispatch_skill_script(
        self,
        *,
        task_ref: BackendRef,
        run_ref: BackendRef,
        origin_ref: BackendRef,
        invocation_id: str,
    ) -> dict[str, Any] | None:
        """Request execution of the action already claimed by the trusted host."""
        from .skill_dispatch import MANAGED_SKILL_PATH

        return await self._request(
            "POST",
            MANAGED_SKILL_PATH,
            payload={
                "version": 1,
                "local_task_ref": task_ref.to_dict(),
                "local_run_ref": run_ref.to_dict(),
                "origin_run_ref": origin_ref.to_dict(),
                "invocation_id": invocation_id,
                **self._reported_fingerprint(),
            },
        )

    # -- transport ---------------------------------------------------------------

    def _new_nonce(self) -> str:
        import secrets as secrets_mod

        return f"n-{secrets_mod.token_hex(16)}"

    def _record_config_drift(self, error: dict[str, Any]) -> str | None:
        """Surface a config-drift rejection as channel state (not just a log).

        Returns the drift reason when the response is the platform's
        expected-configuration gate; the counter makes the rejections visible
        on the health surface.
        """

        if error.get("code") != "config-drift":
            return None
        reason = str(error.get("message") or "configuration fingerprint rejected")
        self.last_config_drift = reason
        self.stats.config_drift_rejections += 1
        logger.warning("managed channel: expected-configuration gate rejected new work: %s", reason)
        return reason

    def _reported_fingerprint(self) -> dict[str, str]:
        """The config-fingerprint request field when a provider is wired."""

        if self._config_fingerprint is None:
            return {}
        return {"config_fingerprint": self._config_fingerprint()}

    async def _exchange_credential(self) -> dict[str, Any] | None:
        nonce = self._new_nonce()
        answer = issue_challenge_answer(self._secret, nonce)
        payload = await self._request(
            "POST",
            "/managed/host/credential",
            payload={
                "workspace_id": self._workspace_id,
                "trust_root": self._trust_root,
                "nonce": nonce,
                "answer": answer,
                "host_id": self._host_id,
                **self._reported_fingerprint(),
            },
            auth=False,
        )
        if payload is None:
            return None
        self._credential = payload.get("credential")
        return self._credential

    async def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        auth: bool = True,
        tolerate: tuple[int, ...] = (),
    ) -> dict[str, Any] | None:
        """One channel call; None = tolerated failure (loop degrades, never crashes)."""

        import httpx

        route = path.split("?", 1)[0]
        is_pull = route == "/managed/host/pull"
        headers: dict[str, str] = {}
        if auth:
            if self._credential is None:
                credential = await self._exchange_credential()
                if credential is None:
                    if is_pull:
                        self.authorization_revoked = True
                    return None
            headers["Authorization"] = "ManagedBearer " + json.dumps(self._credential)
        url = self._base_url + path
        try:
            if self._transport is not None:
                client = httpx.AsyncClient(transport=self._transport, base_url=self._base_url)
            else:
                client = httpx.AsyncClient(base_url=self._base_url)
            async with client:
                response = await client.request(method, url, json=payload, headers=headers, timeout=30.0)
        except httpx.HTTPError as exc:
            if is_pull:
                self.authorization_revoked = True
            logger.warning("managed channel %s %s failed: %s", method, path, exc)
            return None
        if response.is_error:
            if is_pull:
                self.authorization_revoked = True
            try:
                detail = response.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            error = detail.get("error") if isinstance(detail, dict) else None
            if isinstance(error, dict):
                if response.status_code == 403 and error.get("code") in ("enrollment-inactive", "kill-switch-frozen"):
                    # Both codes close new work for this host: the platform's
                    # enrollment gate and its kill switch (M2-T4) are observed
                    # through the same channel surface, so the managed
                    # revocation view refuses protected actions until a later
                    # successful pull clears the flag below.
                    self.authorization_revoked = True
                if self._record_config_drift(error) is not None:
                    return None
        if response.status_code == 401 and auth:
            self._credential = None
        if response.status_code in tolerate:
            logger.info("managed channel %s %s tolerated %d", method, path, response.status_code)
            return None
        if not response.is_success:
            logger.warning("managed channel %s %s returned %d", method, path, response.status_code)
            return None
        try:
            payload = response.json() if response.content or is_pull else {}
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if is_pull:
                self.authorization_revoked = True
            # A success status with an unreadable body confirms nothing.
            logger.warning(
                "managed channel %s %s answered %d without a JSON object", method, path, response.status_code
            )
            return None
        if is_pull:
            self.last_config_drift = None
            self.authorization_revoked = False
        return payload


@dataclass(frozen=True)
class ManagedIdentity:
    """The host's managed execution identity (accept stamp ↔ engine check)."""

    principal: str
    domains: tuple[str, ...]


async def apply_managed_command(
    item: dict[str, Any],
    *,
    durable: DurableRuntime,
    engine: ExecutionEngine,
    check_wake: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
) -> dict[str, Any] | None:
    """Apply a managed command through the host's durable ledger."""

    from hecate_durable.contracts.durable import (
        CommandState,
        ControlCommandKind,
        ControlCommandRecord,
        TaskLifecycleState,
    )
    from hecate_durable.contracts.references import BackendRef

    command = item["command"]
    local_task_ref = BackendRef.from_dict(item["local_task_ref"])
    local_run_ref = BackendRef.from_dict(item["local_run_ref"])

    def settled_effect(state: CommandState, successor_run_ref: BackendRef | None = None) -> dict[str, Any]:
        return {
            "command_id": command["command_id"],
            "state": state.value,
            "local_task_ref": local_task_ref.to_dict(),
            "local_run_ref": local_run_ref.to_dict(),
            "successor_run_ref": successor_run_ref.to_dict() if successor_run_ref is not None else None,
        }

    kind = ControlCommandKind(command["kind"])
    previous = await asyncio.to_thread(durable.store.get, command["command_id"])
    if previous is not None and (previous.kind, previous.task_ref, previous.run_ref) != (
        kind,
        local_task_ref,
        local_run_ref,
    ):
        return None
    if previous is not None and previous.state in (
        CommandState.APPLIED,
        CommandState.REJECTED,
        CommandState.EXPIRED,
    ):
        effect_run = previous.extra.get("effect_run_ref")
        successor = BackendRef.from_dict(effect_run) if isinstance(effect_run, dict) else None
        if successor == local_run_ref:
            successor = None
        return settled_effect(previous.state, successor)

    receipt_only = item.get("receipt_only") is True
    expires_at = command.get("expires_at")
    if expires_at is not None:
        deadline = datetime.fromisoformat(expires_at)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        if deadline <= datetime.now(UTC):
            if previous is not None:
                expired = await asyncio.to_thread(durable.store.transition, command["command_id"], CommandState.EXPIRED)
            else:
                expired = await asyncio.to_thread(
                    durable.store.record,
                    ControlCommandRecord(
                        command_id=command["command_id"],
                        kind=ControlCommandKind(command["kind"]),
                        issuer=command["issuer"],
                        task_ref=local_task_ref,
                        run_ref=local_run_ref,
                        issued_at=command["issued_at"],
                        expires_at=expires_at,
                        state=CommandState.EXPIRED,
                        detail_ns=command.get("detail_ns") or {},
                        payload=command.get("payload") or {},
                        payload_schema_ref=command.get("payload_schema_ref"),
                    ),
                )
            return settled_effect(expired.state)

    if kind in (ControlCommandKind.PROVIDE_INPUT, ControlCommandKind.RESUME):
        decision = await check_wake(item) if check_wake is not None else "hold"
        if decision == "revoked":
            if previous is not None:
                await asyncio.to_thread(durable.store.transition, command["command_id"], CommandState.REJECTED)
            else:
                await asyncio.to_thread(
                    durable.store.record,
                    ControlCommandRecord(
                        command_id=command["command_id"],
                        kind=kind,
                        issuer=command["issuer"],
                        task_ref=local_task_ref,
                        run_ref=local_run_ref,
                        issued_at=command["issued_at"],
                        expires_at=expires_at,
                        state=CommandState.REJECTED,
                    ),
                )
            return settled_effect(CommandState.REJECTED)
        if decision != "allow" or receipt_only:
            return None
        input_payload = command.get("payload") or {}
        if kind is ControlCommandKind.RESUME:
            input_payload = None
        receipt, _reason = await asyncio.to_thread(
            durable.apply_wake,
            command_id=command["command_id"],
            kind=kind.value,
            issuer=command["issuer"],
            task_ref=local_task_ref,
            run_ref=local_run_ref,
            wait_token=str((command.get("detail_ns") or {}).get("wait_token") or ""),
            input_payload=input_payload,
            approval_ref=(command.get("detail_ns") or {}).get("approval_ref"),
            expires_at=expires_at,
            input_validator=engine.validate_run_input,
            # The autonomous harnesses (controller loop and the Deep Agents
            # adapter) bind wakes to the durable run: their input wakes
            # record immutable revisions at the committed boundary instead
            # of overwriting the latest snapshot, mirroring the local wake
            # path.
            controller_loop=bool(getattr(engine, "_controller_loop", False)),
        )
        current_run = await asyncio.to_thread(durable.store.run_for_task, local_task_ref)
        successor = current_run if current_run != local_run_ref else None
        if receipt.state in (CommandState.APPLIED, CommandState.REJECTED, CommandState.EXPIRED):
            return settled_effect(receipt.state, successor)
        return None

    if kind is ControlCommandKind.CANCEL:
        record = await asyncio.to_thread(
            durable.record_cancel,
            command_id=command["command_id"],
            issuer=command["issuer"],
            task_ref=local_task_ref,
            run_ref=local_run_ref,
        )
        if record.state in (CommandState.APPLIED, CommandState.REJECTED, CommandState.EXPIRED):
            return settled_effect(record.state)
        state_record = await asyncio.to_thread(durable.store.get_task_state, local_task_ref)
        if state_record is None or state_record.lifecycle_state in (
            TaskLifecycleState.SUCCEEDED,
            TaskLifecycleState.FAILED,
            TaskLifecycleState.CANCELLED,
            TaskLifecycleState.RECONCILIATION_REQUIRED,
        ):
            rejected = await asyncio.to_thread(durable.store.transition, command["command_id"], CommandState.REJECTED)
            return settled_effect(rejected.state)
        if state_record.lifecycle_state in (
            TaskLifecycleState.QUEUED,
            TaskLifecycleState.WAITING_INPUT,
            TaskLifecycleState.WAITING_APPROVAL,
        ):
            try:
                await asyncio.to_thread(
                    durable.store.apply_task_state,
                    local_task_ref,
                    TaskLifecycleState.CANCELLED,
                    expected_revision=state_record.revision,
                    applied_command_id=command["command_id"],
                )
            except ValueError:
                if engine.request_cancel(local_run_ref.id, command_id=command["command_id"]):
                    return None
                latest = await asyncio.to_thread(durable.store.get, command["command_id"])
                return (
                    settled_effect(latest.state)
                    if latest is not None and latest.state in (CommandState.APPLIED, CommandState.REJECTED)
                    else None
                )
            applied = await asyncio.to_thread(durable.store.get, command["command_id"])
            return settled_effect(applied.state if applied is not None else CommandState.APPLIED)
        engine.request_cancel(local_run_ref.id, command_id=command["command_id"])
        return None

    rejected = await asyncio.to_thread(
        durable.store.record,
        ControlCommandRecord(
            command_id=command["command_id"],
            kind=kind,
            issuer=command["issuer"],
            task_ref=local_task_ref,
            run_ref=local_run_ref,
            issued_at=command["issued_at"],
            expires_at=expires_at,
            state=CommandState.REJECTED,
            payload=command.get("payload") or {},
            payload_schema_ref=command.get("payload_schema_ref"),
            detail_ns=command.get("detail_ns") or {},
        ),
    )
    return settled_effect(rejected.state)


class ManagedExecutionScheduler:
    """Serial dispatch of accepted managed tasks through the engine.

    The engine's serial slot is the only execution path: ``drain_once``
    starts at most one accepted (QUEUED/RUNNING) managed task per tick and
    the slot refuses concurrent work. Durable state controls eligibility.
    A refused resume leaves the task eligible for a later tick and lets
    other candidates be tried in this tick.
    """

    def __init__(
        self,
        *,
        store: SqlDurableStore,
        engine: ExecutionEngine,
        associate_attempt: Callable[[BackendRef, BackendRef], Awaitable[dict[str, Any] | None]] | None = None,
        poll_interval_seconds: float = 0.5,
    ) -> None:
        self._store = store
        self._engine = engine
        self._associate_attempt = associate_attempt
        self._poll_interval = poll_interval_seconds
        self._loop_task: asyncio.Task[None] | None = None

    async def drain_once(self) -> bool:
        """Start at most one accepted managed task; True when one started."""

        if self._engine.closing or self._engine.busy:
            return False
        from hecate_durable.contracts.durable import TaskLifecycleState

        resumable = self._store.list_tasks(states={TaskLifecycleState.QUEUED, TaskLifecycleState.RUNNING})
        for record in resumable:
            if record.task_ref.issuer_domain != MANAGED_ISSUER:
                continue
            if self._engine.busy:
                return False
            run_ref = self._store.run_for_task(record.task_ref)
            if run_ref is None:
                logger.debug("managed scheduler: task %s has no linked run; retrying", record.task_ref.id)
                continue
            if self._associate_attempt is not None:
                association = await self._associate_attempt(record.task_ref, run_ref)
                if association is None:
                    # Do not execute a successor until the platform has a
                    # durable mapping for its facts and subsequent events.
                    logger.debug(
                        "managed scheduler: attempt association unavailable for %s (%s); retrying",
                        record.task_ref.id,
                        run_ref.id,
                    )
                    continue
            try:
                run_id = self._engine.resume_managed(record.task_ref, run_ref)
            except Exception as exc:
                from .engine import EvidenceUnavailableError

                if not isinstance(exc, EvidenceUnavailableError):
                    raise
                # Local evidence unwritable refuses NEW protected work; the
                # accepted task is retained and retried on a later tick.
                logger.warning("managed scheduler: evidence unavailable; task %s retained", record.task_ref.id)
                return False
            if run_id is not None:
                return True
            logger.debug("managed scheduler: task %s was not resumed this tick", record.task_ref.id)
        return False

    async def run_forever(self) -> None:
        while True:
            try:
                started = await self.drain_once()
            except Exception:  # noqa: BLE001 — the loop outlives a bad cycle
                logger.exception("managed scheduler cycle failed; will retry")
                started = False
            await asyncio.sleep(0.05 if started else self._poll_interval)

    def start(self) -> None:
        self._loop_task = asyncio.get_running_loop().create_task(self.run_forever())

    async def stop(self) -> None:
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task


async def record_lease_fenced_outcome(store: SqlDurableStore, handle: LeaseHandle, action_key: str) -> None:
    """Guard helper: a fenced write under an expired dispatch lease raises."""

    current = store.leases.current_token(f"dispatch:{handle.lease_key}")
    if current != handle.fencing_token:
        raise StaleFenceError(handle.lease_key, handle.fencing_token, current if current is not None else -1)
