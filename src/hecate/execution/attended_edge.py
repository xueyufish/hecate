"""Attended edge waits for versioned fixed processes.

A trusted handler declares the request, responder, schema and absolute
deadline. Result callbacks carry a stable reference and content digest.
The existing waiting-input state and its token/revision CAS own delivery.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from hecate_durable.contracts.durable import canonical_request_digest

from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.core.output_schema import check_output_schema, output_schema_error

ATTENDED_EDGE_WAIT_KIND = "attended_edge_wait"
ATTENDED_EDGE_RESULT_SCHEMA = "urn:hecate:attended-edge-result/1"


def edge_wait_contract(
    *,
    task_ref: BackendRef,
    run_ref: BackendRef,
    step_id: str,
    request_id: str,
    subject: str,
    result_schema: dict[str, Any],
    deadline: str,
) -> dict[str, Any]:
    """Create an immutable versioned request bound to the active run and step."""
    import uuid

    if task_ref.kind is not RefKind.TASK or run_ref.kind is not RefKind.RUN:
        raise ValueError("attended edge request requires task and run references")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 256 for v in (step_id, request_id, subject)):
        raise ValueError("attended edge request identity is incomplete")
    subject = str(uuid.UUID(subject))
    due = datetime.fromisoformat(deadline)
    if due.tzinfo is None:
        raise ValueError("attended edge deadline must include timezone")
    if not isinstance(result_schema, dict):
        raise ValueError("attended edge result schema must be an object")
    check_output_schema(result_schema)
    return {
        "kind": ATTENDED_EDGE_WAIT_KIND,
        "version": 1,
        "task_ref": task_ref.to_dict(),
        "run_ref": run_ref.to_dict(),
        "step_id": step_id,
        "request_id": request_id,
        "subject": subject,
        "result_schema": result_schema,
        "deadline": due.astimezone(UTC).isoformat(),
    }


def parse_edge_wait(value: Any) -> dict[str, Any]:
    """Revalidate persisted request facts and reject malformed declarations."""
    if (
        not isinstance(value, dict)
        or value.get("kind") != ATTENDED_EDGE_WAIT_KIND
        or type(value.get("version")) is not int
        or value["version"] != 1
    ):
        raise ValueError("invalid attended edge wait contract")
    try:
        parsed = edge_wait_contract(
            task_ref=BackendRef.from_dict(value["task_ref"]),
            run_ref=BackendRef.from_dict(value["run_ref"]),
            step_id=value["step_id"],
            request_id=value["request_id"],
            subject=value["subject"],
            result_schema=value["result_schema"],
            deadline=value["deadline"],
        )
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("malformed attended edge wait contract") from exc
    if parsed != value:
        raise ValueError("attended edge wait contract is not canonical")
    return parsed


def verify_edge_result(
    contract: dict[str, Any], payload: dict[str, Any], *, subject: str, task_ref: BackendRef, run_ref: BackendRef
) -> dict[str, Any]:
    """Verify responder, original run/request binding, result reference and integrity."""
    contract = parse_edge_wait(contract)
    if (
        contract["subject"] != subject
        or contract["task_ref"] != task_ref.to_dict()
        or contract["run_ref"] != run_ref.to_dict()
        or payload.get("request_id") != contract["request_id"]
        or payload.get("step_id") != contract["step_id"]
        or payload.get("run_ref") != contract["run_ref"]
    ):
        raise ValueError("attended edge result does not match the authorized request")
    if set(payload) != {"request_id", "step_id", "run_ref", "status", "result_ref", "result", "result_digest"}:
        raise ValueError("invalid attended edge result fields")
    reference = payload["result_ref"]
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 1024:
        raise ValueError("attended edge result reference is required")
    if payload["status"] not in ("succeeded", "failed"):
        raise ValueError("unknown attended edge result status")
    if canonical_request_digest({"result": payload["result"]}) != payload["result_digest"]:
        raise ValueError("attended edge result digest mismatch")
    if payload["status"] == "succeeded":
        violation = output_schema_error(payload["result"], contract["result_schema"])
        if violation:
            raise ValueError(f"attended edge result violates the pinned schema: {violation}")
    return {**payload, "subject": subject, "contract_digest": canonical_request_digest(contract)}


async def await_edge_result(
    store: Any,
    task_ref: BackendRef,
    run_ref: BackendRef,
    *,
    step_id: str,
    request_id: str,
    subject: str,
    result_schema: dict[str, Any],
    deadline: str,
) -> dict[str, Any]:
    """Read a settled result or signal a park without making an external call."""
    from hecate_runtime.errors import ExecutionStoppedError

    from hecate.contracts.execution.durable import ControlCommandKind
    from hecate.execution.task_dispatcher import TaskWaitingSignalError

    contract = edge_wait_contract(
        task_ref=task_ref,
        run_ref=run_ref,
        step_id=step_id,
        request_id=request_id,
        subject=subject,
        result_schema=result_schema,
        deadline=deadline,
    )
    payload = await asyncio.to_thread(store.get_task_input, task_ref) or {}
    responses = payload.get("_attended_edge_results") or {}
    if not isinstance(responses, dict):
        raise ExecutionStoppedError("needs_review", "persisted attended edge result index is malformed")
    result = responses.get(request_id)
    if result is not None:
        try:
            provided = {k: v for k, v in result.items() if k not in ("subject", "contract_digest")}
            verified = verify_edge_result(
                contract, provided, subject=contract["subject"], task_ref=task_ref, run_ref=run_ref
            )
            if result != verified:
                raise ValueError("persisted attended edge result binding changed")
        except (AttributeError, TypeError, ValueError) as exc:
            raise ExecutionStoppedError("needs_review", str(exc)) from exc
        return result
    if datetime.fromisoformat(contract["deadline"]) <= datetime.now(UTC):
        raise ExecutionStoppedError("attended_edge_wait_expired", "attended edge request expired")
    raise TaskWaitingSignalError(ControlCommandKind.PROVIDE_INPUT, contract)
