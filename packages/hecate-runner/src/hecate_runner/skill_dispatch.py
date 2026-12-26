"""The signed binding and live output contract for a managed Skill script."""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import Unresolvable

MANAGED_SKILL_TOOL = "execute_skill_script"
MANAGED_SKILL_PATH = "/managed/host/skill-script"
MANAGED_SKILL_RESULT_BYTES = 8192
MANAGED_SKILL_SUCCEEDED_WITHHELD = "succeeded_withheld"


@dataclass(frozen=True)
class ManagedSkillBinding:
    """One operator-selected script, pinned by the signed artifact."""

    skill_version: str
    package_sha256: str
    script: str

    @classmethod
    def from_dict(cls, raw: object) -> ManagedSkillBinding:
        """Validate the signed, catalog-relative target declaration."""
        if not isinstance(raw, dict) or set(raw) != {"skill_version", "package_sha256", "script"}:
            raise ValueError("managed Skill requires exactly one version, package digest and script")
        version, digest, script = (raw[key] for key in ("skill_version", "package_sha256", "script"))
        if not all(isinstance(value, str) for value in (version, digest, script)):
            raise ValueError("managed Skill binding fields must be strings")
        skill_id, _, revision = version.partition(":")
        if str(UUID(skill_id)) != skill_id or not re.fullmatch(r"[1-9][0-9]{0,9}", revision):
            raise ValueError("managed Skill version must identify a pinned catalog revision")
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("managed Skill package digest must be a SHA-256 digest")
        parts = script.split("/")
        if (
            len(parts) < 3
            or parts[1] != "scripts"
            or len(script) > 256
            or not script.endswith(".py")
            or any(part in {"", ".", ".."} or not re.fullmatch(r"[a-zA-Z0-9._-]+", part) for part in parts)
        ):
            raise ValueError("managed Skill script must name a catalog-relative Python script")
        return cls(version, digest, script)

    def to_dict(self) -> dict[str, str]:
        """Return the target binding for the management channel."""
        return asdict(self)


def _reject_nonfinite_json(value: str) -> Any:
    raise ValueError("non-finite JSON value")


def _parse_finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def managed_skill_output_matches(content: str, schema: dict | bool) -> bool:
    """Validate one deterministic stdout representation without exposing violations."""
    value: Any = content
    if not isinstance(schema, dict) or schema.get("type") != "string":
        try:
            value = json.loads(content, parse_constant=_reject_nonfinite_json, parse_float=_parse_finite_json_float)
        except ValueError:
            # Plain stdout is a string. Structured types still reject it.
            pass
        except RecursionError:
            return False
    try:
        return Draft202012Validator(schema, registry=Registry()).is_valid(value)
    except (Unresolvable, RecursionError, ValueError, TypeError, OverflowError, re.error):
        # Resolution and validator errors can carry instance values.
        return False


MANAGED_SKILL_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["domain", "argv"],
    "additionalProperties": False,
    "properties": {
        "domain": {"type": "string", "minLength": 1, "maxLength": 128},
        "argv": {
            "type": "array",
            "maxItems": 16,
            "items": {"type": "string", "maxLength": 256, "pattern": r"^[^\u0000]*$"},
        },
    },
}
