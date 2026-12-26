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
