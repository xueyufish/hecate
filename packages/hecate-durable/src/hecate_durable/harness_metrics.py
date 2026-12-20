"""Task-scoped durable accounting for host-managed harness model calls."""

from __future__ import annotations

from typing import Any

from hecate_durable.contracts.references import BackendRef


class DurableHarnessMetrics:
    """Maintain cumulative admitted call and available usage facts under the dispatch fence."""

    def __init__(self, store: Any, task_ref: BackendRef) -> None:
        self.store = store
        self.task_ref = task_ref

    def snapshot(self) -> tuple[int | None, dict[str, int] | None, int]:
        """Read cumulative call count, known token usage and observed system-prompt size."""
        task = self.store.get_task_state(self.task_ref)
        if task is None:
            raise ValueError("harness task state is missing")
        extra = task.extra or {}
        count = extra.get("harness_model_calls")
        usage = extra.get("harness_model_usage")
        system_chars = extra.get("harness_model_system_chars", 0)
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError("harness cumulative model call history is invalid")
        if usage is not None and (
            not isinstance(usage, dict)
            or any(
                type(usage.get(key)) is not int or usage[key] < 0
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "model_calls")
            )
        ):
            raise ValueError("harness cumulative model usage history is invalid")
        if type(system_chars) is not int or system_chars < 0:
            raise ValueError("harness system prompt accounting is invalid")
        return count, usage, system_chars

    def begin(
        self, messages: list[dict], lease: Any, snapshot: tuple[int | None, dict[str, int] | None, int] | None = None
    ) -> None:
        """Persist one admitted call and the largest observed system prompt size."""
        count, _, prior_chars = snapshot if snapshot is not None else self.snapshot()
        system_chars = sum(
            len(str(message.get("content") or "")) for message in messages if message.get("role") == "system"
        )
        self.store.update_task_extra(
            self.task_ref,
            {"harness_model_calls": (count or 0) + 1, "harness_model_system_chars": max(prior_chars, system_chars)},
            lease=lease,
        )

    def rollback_unissued(self, snapshot: tuple[int | None, dict[str, int] | None, int], lease: Any) -> None:
        """Remove the last provisional call only when provider dispatch is known not to have occurred."""
        prior_count, prior_usage, prior_system_chars = snapshot
        task = self.store.get_task_state(self.task_ref)
        if task is None:
            raise ValueError("harness task state is missing")
        extra = task.extra or {}
        count = extra.get("harness_model_calls") or 0
        if count == (prior_count or 0) and extra.get("harness_model_usage") == prior_usage:
            # Admission may have failed before the provisional write committed.
            return
        if count != (prior_count or 0) + 1 or extra.get("harness_model_usage") != prior_usage:
            raise ValueError("unissued model accounting no longer matches its provisional call")
        self.store.update_task_extra(
            self.task_ref,
            {"harness_model_calls": prior_count or 0, "harness_model_system_chars": prior_system_chars},
            expected_revision=task.revision,
            lease=lease,
        )

    def record_usage(self, usage: dict[str, Any] | None, lease: Any) -> None:
        """Add a model call's provider-reported tokens; unavailable usage remains unknown."""
        if not usage:
            return
        _, previous, _ = self.snapshot()
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = usage.get("total_tokens")
        delta = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": int(total) if total is not None else prompt + completion,
            "model_calls": 1,
        }
        if any(value < 0 for value in delta.values()):
            raise ValueError("harness provider usage is invalid")
        accumulated = {key: (previous or {}).get(key, 0) + value for key, value in delta.items()}
        self.store.update_task_extra(self.task_ref, {"harness_model_usage": accumulated}, lease=lease)
