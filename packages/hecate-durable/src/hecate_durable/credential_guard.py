"""Stdlib-only plaintext-credential guard for persistence write boundaries.

M1-T5a: every persistence write in the durable kernel (task submissions and
input payloads, checkpoint channel state, action outcome payloads, the
outbox event log) carries zero plaintext API keys / tokens / passwords — a
secret-shaped field with a plaintext value is replaced by a
``{"secret_ref": "redacted:<digest-prefix>"}`` reference before it is
stored. This module is a pure-stdlib copy of the grammar defined
authoritatively by ``hecate_governance.secrets``: the kernel is
self-contained and must not import governance or any other workspace
package, so the copy is pinned by the credential-guard tests on both sides.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

SECRET_KEY_PATTERN = re.compile(
    r"(?:^|[_.-])(api[_-]?key|secret|token|password|passwd|credential|private[_-]?key|access[_-]?token)(?:$|[_.-])",
    re.IGNORECASE,
)
REF_PREFIXES = ("env:", "file:", "ref:", "vault://")
SECRET_REF_KEY = "secret_ref"  # noqa: S105 - reference key name, not a credential
REDACTED_PREFIX = "redacted:"
_BEARER_CREDENTIAL = re.compile(r"Bearer[ \t]+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)

# M1-T5a: credentials the SERVER itself holds (settings-declared API keys,
# JWT secrets, webhook tokens ...), registered at composition time. Their
# VALUES are reference-ized wherever they appear in serialized or free-text
# payloads at the persistence boundaries — key-shape rules alone cannot see
# a credential hiding inside an unstructured string.
_KNOWN_CREDENTIALS: set[str] = set()


def register_known_credentials(values: object) -> int:
    """Register server-known credential values; returns the count newly added.

    Registration is EXPLICIT operator intent (M1-T5a): any non-empty
    registered value — including short materialized credentials a length
    gate used to exclude — is reference-ized wherever it occurs in
    serialized or free-text payloads, independent of field names.
    Short values are matched at token boundaries.
    """
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        return 0
    added = 0
    for value in values:
        if isinstance(value, str) and value and value not in _KNOWN_CREDENTIALS:
            _KNOWN_CREDENTIALS.add(value)
            added += 1
    return added


def known_credentials() -> frozenset[str]:
    """The currently registered server-known credential values."""
    return frozenset(_KNOWN_CREDENTIALS)


def _redact_known_substrings(node: str, path: str, findings: list[str]) -> str | None:
    """Replace known credential values inside a string; None when untouched."""
    known = sorted(_KNOWN_CREDENTIALS.copy(), key=lambda value: (-len(value), value))
    if not known:
        return None
    # Match short credentials as whole tokens. Scan only the original
    # text so one credential cannot rewrite another one's reference.
    patterns = [re.escape(value) if len(value) >= 8 else rf"(?<!\w){re.escape(value)}(?!\w)" for value in known]

    def reference(match: re.Match[str]) -> str:
        digest = hashlib.sha256(match[0].encode("utf-8")).hexdigest()[:12]
        return f"[{SECRET_REF_KEY}:{REDACTED_PREFIX}{digest}]"

    result, count = re.subn("|".join(patterns), reference, node)
    if count:
        findings.append(path)
        return result
    return None


__all__ = [
    "find_plaintext_credentials",
    "is_secret_reference",
    "redact_plaintext_credentials",
]


def is_secret_reference(value: str) -> bool:
    """Whether the value looks like a resolvable secret reference."""
    return any(value.startswith(prefix) for prefix in REF_PREFIXES)


def find_plaintext_credentials(value: Any) -> list[str]:
    """Dotted paths of secret-shaped fields carrying plaintext values.

    Recurses through mappings and lists at arbitrary depth. Booleans under
    secret-shaped keys are configuration flags, not leaks; a value already
    carrying the canonical ``secret_ref`` reference object (or an
    ``env:``/``file:``/``ref:``/``vault://`` string) is accepted.
    """
    findings: list[str] = []
    _walk(value, "", findings)
    return findings


def redact_plaintext_credentials(value: Any) -> tuple[Any, list[str]]:
    """Return ``(sanitized_copy, findings)`` with plaintext credentials reference-ized.

    The input is never mutated; every detected plaintext value is replaced
    by ``{SECRET_REF_KEY: REDACTED_PREFIX + <sha256-prefix>}`` so repeated
    leaks correlate without revealing the secret.
    """
    findings: list[str] = []
    sanitized = _redact(deepcopy(value), "", findings)
    return sanitized, findings


def _is_secret_key(key: object) -> bool:
    return bool(isinstance(key, str) and SECRET_KEY_PATTERN.search(key))


def _is_plaintext(value: object) -> bool:
    return not (
        isinstance(value, bool)
        or (isinstance(value, str) and (is_secret_reference(value) or value.startswith(REDACTED_PREFIX)))
        or (isinstance(value, Mapping) and isinstance(value.get(SECRET_REF_KEY), str))
    )


def _digest_prefix(value: object) -> str:
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return REDACTED_PREFIX + digest[:12]


def _walk(node: object, path: str, findings: list[str]) -> None:
    if isinstance(node, Mapping):
        for key, child in node.items():
            child_path = f"{path}.{key}" if path else str(key)
            if _is_secret_key(key) and _is_plaintext(child):
                findings.append(child_path)
            _walk(child, child_path, findings)
            # M1-T5a: a known credential VALUE can hide in a mapping KEY —
            # the traversal matches keys as well as values (the helper
            # records the finding itself).
            _redact_known_substrings(str(key), child_path + ":key", findings)
    elif isinstance(node, (list, tuple)):
        for index, child in enumerate(node):
            _walk(child, f"{path}[{index}]", findings)
    elif isinstance(node, str):
        if _BEARER_CREDENTIAL.fullmatch(node.strip()) and findings[-1:] != [path]:
            findings.append(path)
        if _redact_known_substrings(node, path, findings) is not None and findings[-1:] != [path]:
            findings.append(path)


def _redact(node: Any, path: str, findings: list[str]) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, child in node.items():
            child_path = f"{path}.{key}" if path else str(key)
            # M1-T5a: known credentials hiding in mapping KEYS are
            # reference-ized in the persisted key too.
            safe_key = _redact_known_substrings(str(key), child_path + ":key", findings) or str(key)
            if _is_secret_key(key) and _is_plaintext(child):
                out[safe_key] = {SECRET_REF_KEY: _digest_prefix(child)}
                findings.append(child_path)
            else:
                out[safe_key] = _redact(child, child_path, findings)
        return out
    if isinstance(node, list):
        return [_redact(child, f"{path}[{index}]", findings) for index, child in enumerate(node)]
    if isinstance(node, tuple):
        return tuple(_redact(child, f"{path}[{index}]", findings) for index, child in enumerate(node))
    if isinstance(node, str):
        known = _redact_known_substrings(node, path, findings)
        if known is not None:
            return known
        if _BEARER_CREDENTIAL.fullmatch(node.strip()):
            findings.append(path)
            return {SECRET_REF_KEY: _digest_prefix(node)}
    return node
