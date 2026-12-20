"""Offline JSON Schema checks for user-declared execution output contracts."""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator, SchemaError

_SINGLE_SCHEMA = (
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "contains",
    "not",
    "if",
    "then",
    "else",
    "items",
    "additionalItems",
    "unevaluatedItems",
    "contentSchema",
)
_SCHEMA_MAPS = ("$defs", "definitions", "properties", "patternProperties", "dependentSchemas", "dependencies")
_SCHEMA_ARRAYS = ("allOf", "anyOf", "oneOf", "prefixItems")


def check_output_schema(schema: dict[str, Any]) -> None:
    """Check schema syntax and prohibit network retrieval during validation."""
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"invalid output_schema: {exc.message}") from exc
    pending: list[Any] = [schema]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for keyword in ("$ref", "$dynamicRef"):
                reference = item.get(keyword)
                if reference is not None and (not isinstance(reference, str) or not reference.startswith("#")):
                    raise ValueError("output_schema references must be local fragments")
            # Data in const/examples and property names are not schema keywords.
            pending.extend(item[key] for key in _SINGLE_SCHEMA if key in item)
            for key in _SCHEMA_MAPS:
                children = item.get(key)
                if isinstance(children, dict):
                    pending.extend(children.values())
            for key in _SCHEMA_ARRAYS:
                children = item.get(key)
                if isinstance(children, list):
                    pending.extend(children)
        elif isinstance(item, list):
            pending.extend(item)


def check_persistable_output_schema(schema: dict[str, Any]) -> None:
    """Reject credential material in schema literals while preserving property definitions."""
    from hecate_durable.credential_guard import find_plaintext_credentials

    def reject_credentials(value: Any) -> None:
        if find_plaintext_credentials(value):
            raise ValueError("output schema contains credential material and cannot be persisted")

    pending: list[Any] = [schema]
    while pending:
        item = pending.pop()
        if not isinstance(item, dict):
            reject_credentials(item)
            continue
        for key, child in item.items():
            reject_credentials(key)
            if key in _SCHEMA_MAPS and isinstance(child, dict):
                # Map keys identify fields or local schemas, not credential
                # values. The definitions still have their own literal checks.
                for name, subschema in child.items():
                    reject_credentials(name)
                    pending.append(subschema)
            elif key in _SINGLE_SCHEMA:
                pending.append(child)
            elif key in _SCHEMA_ARRAYS and isinstance(child, list):
                pending.extend(child)
            else:
                reject_credentials({key: child})


def output_schema_error(document: Any, schema: dict[str, Any]) -> str | None:
    """Return a validation or reference-resolution violation without fetching URLs."""
    try:
        check_output_schema(schema)
        error = next(Draft202012Validator(schema).iter_errors(document), None)
    except Exception as exc:
        # Unresolvable local references are invalid contracts, not server errors.
        return f"output schema cannot be evaluated: {exc}"
    return error.message if error is not None else None


def strip_markdown_fence(content: Any) -> Any:
    """Strip one wrapping markdown code fence from string content.

    Real models frequently emit ```json fences around otherwise-valid
    documents; downstream parsers expect the bare document.
    """
    if not isinstance(content, str):
        return content
    text = content.strip()
    if text.startswith("```") and text.endswith("```"):
        first_newline = text.find("\n")
        body = text[first_newline + 1 : -3] if first_newline != -1 else text[3:-3]
        return body.strip()
    return content


def validate_output_schema(content: Any, output_schema: dict | None) -> str | None:
    """First JSON-Schema violation for the final assistant content, if any.

    Content is expected to be a JSON document when a schema is declared;
    non-JSON content fails with the parse error. A single wrapping markdown
    code fence is stripped before parsing. Returns None when valid or when
    no schema is declared.
    """
    if output_schema is None:
        return None
    import json as _json

    content = strip_markdown_fence(content)
    if isinstance(content, str):
        try:
            document = _json.loads(content)
        except _json.JSONDecodeError as exc:
            return f"final answer is not valid JSON: {exc.msg} at position {exc.pos}"
    else:
        document = content
    return output_schema_error(document, output_schema)


def schema_feedback(violation: str) -> str:
    """Provide one model round with the final output validation error."""
    return f"Your response violates the required output schema: {violation}. Respond again satisfying the schema."
