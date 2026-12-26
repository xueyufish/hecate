"""The signed binding and live output contract for a managed Skill script."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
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


def _exact_json_number(token: str) -> int | Fraction:
    # Bound both conversion and the expansion of decimal exponents.
    if len(token) > 4096:
        raise ValueError("JSON number exceeds supported size")
    value = Decimal(token)
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or abs(exponent) > 4096 or value.adjusted() > 308:
        raise ValueError("JSON number exceeds supported range")
    exact = Fraction(value)
    return exact.numerator if exact.denominator == 1 else exact


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _exact_schema_values(value: Any) -> Any:
    if isinstance(value, float):
        return _exact_json_number(str(value))
    if isinstance(value, dict):
        return {key: _exact_schema_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_exact_schema_values(item) for item in value]
    return value


class _SchemaPairs(list[tuple[str, Any]]):
    """Preserve object members until the managed schema subtree is selected."""


class _SchemaNumber(str):
    """Preserve numeric tokens during managed schema selection."""


def load_managed_skill_output_schema(content: bytes) -> dict | bool | None:
    """Read the configured managed output schema with its exact numeric values."""
    raw = json.loads(
        content,
        object_pairs_hook=_SchemaPairs,
        parse_float=_SchemaNumber,
        parse_int=_SchemaNumber,
        parse_constant=_SchemaNumber,
    )
    sections = [value for key, value in raw if key == "tool_output_schemas"]
    managed = [
        value
        for section in sections
        if isinstance(section, _SchemaPairs)
        for key, value in section
        if key == MANAGED_SKILL_TOOL
    ]
    if not managed:
        return None
    if len(sections) != 1 or len(managed) != 1:
        raise ValueError("duplicate managed Skill output configuration")
    (schema,) = managed

    def convert(value: Any) -> Any:
        if isinstance(value, _SchemaNumber):
            return _exact_json_number(value)
        if isinstance(value, _SchemaPairs):
            return {key: convert(item) for key, item in _unique_json_object(value).items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        return value

    if not isinstance(schema, (_SchemaPairs, bool)):
        raise ValueError("managed Skill output schema must be an object or boolean")
    return convert(schema)


def managed_skill_output_matches(content: str, schema: dict | bool) -> bool:
    """Validate one deterministic stdout representation without exposing violations."""
    value: Any = content
    if not isinstance(schema, dict) or schema.get("type") != "string":
        try:
            value = json.loads(
                content,
                parse_constant=_reject_nonfinite_json,
                parse_float=_exact_json_number,
                parse_int=_exact_json_number,
                object_pairs_hook=_unique_json_object,
            )
        except json.JSONDecodeError:
            # Plain stdout is a string. Structured types still reject it.
            pass
        except (InvalidOperation, RecursionError, ValueError):
            return False
    try:
        return Draft202012Validator(_exact_schema_values(schema), registry=Registry()).is_valid(value)
    except (InvalidOperation, Unresolvable, RecursionError, ValueError, TypeError, OverflowError, re.error):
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
