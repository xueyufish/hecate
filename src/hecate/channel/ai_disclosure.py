"""Deployment-controlled disclosure at human-facing delivery boundaries."""

from __future__ import annotations

from typing import Any

from fastapi.responses import Response

from hecate.core.config import settings

AI_GENERATED_HEADER = "X-Hecate-AI-Generated"
_AI_LABEL = "[AI-generated]"


def disclosure_headers() -> dict[str, str]:
    """Return transport metadata for a generated HTTP response."""
    return {AI_GENERATED_HEADER: "true"} if settings.AI_DISCLOSURE_MODE == "required" else {}


def disclose_text(text: str) -> str:
    """Supply a visible label when the transport has no disclosure metadata."""
    if settings.AI_DISCLOSURE_MODE == "required" and text and not text.startswith(f"{_AI_LABEL}\n"):
        return f"{_AI_LABEL}\n{text}"
    return text


def disclosure_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Return an A2A metadata envelope with the authoritative platform marker."""
    if settings.AI_DISCLOSURE_MODE == "required":
        return {**metadata, "hecate.aiGenerated": True}
    return metadata


def disclose_chat[ChatResult](result: ChatResult, response: Response) -> ChatResult:
    """Set the marker on either a streaming response or the JSON transport."""
    target = result if isinstance(result, Response) else response
    if target.status_code is None or target.status_code < 400:
        target.headers.update(disclosure_headers())
    return result
