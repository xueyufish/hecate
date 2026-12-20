"""Projection and accumulation of observed provider token usage."""

from typing import Any


def provider_usage(value: Any) -> dict[str, int]:
    """Project token counters only when the provider reported valid values."""
    if not isinstance(value, dict):
        return {}
    prompt = value.get("prompt_tokens")
    completion = value.get("completion_tokens")
    if type(prompt) is not int or type(completion) is not int or prompt < 0 or completion < 0:
        return {}
    total = value.get("total_tokens", prompt + completion)
    if type(total) is not int or total < 0:
        return {}
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


def accumulate_usage(previous: dict[str, int], observed: Any) -> dict[str, int]:
    """Accumulate one provider call's observed usage without inventing counts."""
    usage = provider_usage(observed)
    if not usage:
        return previous
    return {key: previous.get(key, 0) + count for key, count in usage.items()}
