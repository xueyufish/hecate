"""Content mapping and local-only schema validation for live Skill receipts."""

import pytest
from hecate_runner.skill_dispatch import managed_skill_output_matches


@pytest.mark.parametrize(
    ("stdout", "schema", "permitted"),
    [
        ('{"eligible":true}', {"type": "object", "required": ["eligible"]}, True),
        ("{}", {"type": "object", "required": ["eligible"]}, False),
        ('{"eligible":"true"}', {"properties": {"eligible": {"type": "boolean"}}}, False),
        ('{"other":true}', {"type": "object", "additionalProperties": False}, False),
        ("{invalid", {"type": "object"}, False),
        ("true", {"type": "string", "enum": ["true"]}, True),
        ('"hello"', {"type": "string", "const": '"hello"'}, True),
        ("plain", {"anyOf": [{"type": "string"}, {"type": "object"}]}, True),
        ("1", {"anyOf": [{"type": "string"}, {"const": 2}]}, False),
        ("[1,2]", {"type": "array", "items": {"type": "integer"}}, True),
        ("1.25", {"type": "number"}, True),
        ("1", {"type": "integer"}, True),
        ("true", {"type": "boolean"}, True),
        ("null", {"type": "null"}, True),
        ("NaN", {"type": "number"}, False),
        ("1e999", {"type": "number"}, False),
        ("1", {"not": {}}, False),
        ("1", False, False),
        ("1", True, True),
        ("1", {"allOf": [{"type": "number"}, {"const": 1}]}, True),
        ("1", {"oneOf": [{"type": "number"}, {"type": "integer"}]}, False),
        ("1", {"$defs": {"n": {"const": 1}}, "$ref": "#/$defs/n"}, True),
        ("2", {"$defs": {"n": {"const": 1}}, "$ref": "#/$defs/n"}, False),
        ("2", {"$ref": "#/$defs/unknown"}, False),
    ],
)
def test_managed_skill_output_mapping(stdout, schema, permitted):
    assert managed_skill_output_matches(stdout, schema) is permitted


@pytest.mark.parametrize(
    ("stdout", "schema", "permitted"),
    [
        ("1.0000000000000001", {"type": "integer", "maximum": 1}, False),
        ("9007199254740993.0", {"maximum": 9007199254740992}, False),
        ("1e-999", {"const": 0}, False),
        ("0.29", {"multipleOf": 0.01}, True),
        ("1e999", {"type": ["string", "number"], "maximum": 10}, False),
        ('{"quantity":"old","quantity":1}', {"type": ["object", "string"]}, False),
    ],
)
def test_managed_skill_rejects_ambiguous_output_and_preserves_exact_decimals(stdout, schema, permitted):
    assert managed_skill_output_matches(stdout, schema) is permitted


@pytest.mark.parametrize(
    ("stdout", "schema", "permitted"),
    [
        ("1.0", {"type": "integer"}, True),
        ("1e0", {"type": "integer"}, True),
        ("0.291", {"multipleOf": 0.01}, False),
        ("0.9999999999999999", {"minimum": 1}, False),
        ("1.0000000000000001", {"minimum": 1}, True),
        ("-1e-999", {"exclusiveMaximum": 0}, True),
        ("1e-999", {"exclusiveMinimum": 0}, True),
        ("true", {"const": 1}, False),
        ("1.0", {"enum": [1]}, True),
        ("false", {"enum": [0]}, False),
        ("[1.0,1e0]", {"uniqueItems": True}, False),
        ("[1.0,true]", {"uniqueItems": True}, True),
        ('[{"a":1},{"a":2}]', {"type": "array"}, True),
        ('{"a":1,"a":1}', {"type": "object"}, False),
        ('{"outer":{"a":1,"a":2}}', {"type": "object"}, False),
        ('{"x":[{"a":1,"a":1}]}', {"type": "object"}, False),
        (
            '{"quantity":1,"quantity":"bad"}',
            {"type": "object", "properties": {"quantity": {"type": "integer"}}},
            False,
        ),
        (r'{"a":1,"\u0061":2}', {"anyOf": [{"type": "object"}, {"type": "string"}]}, False),
        ("Infinity", {"type": ["number", "string"]}, False),
        ("1e999999", {"type": ["number", "string"]}, False),
    ],
)
def test_strict_managed_json_semantics(stdout, schema, permitted):
    assert managed_skill_output_matches(stdout, schema) is permitted
