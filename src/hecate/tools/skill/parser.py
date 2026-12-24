"""Parse standard SKILL.md frontmatter and Markdown instructions."""

from __future__ import annotations

import re
from typing import Any

import yaml


class _FrontmatterLoader(yaml.SafeLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise ValueError("YAML aliases are not supported in SKILL.md")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError("Duplicate mapping key in SKILL.md")
        return mapping


def _string_list(value: Any, field: str) -> list[str]:
    entries = value.split() if isinstance(value, str) else value
    if not isinstance(entries, list) or any(not isinstance(entry, str) or not entry.strip() for entry in entries):
        raise ValueError(f"SKILL.md {field} must contain nonempty strings")
    return list(dict.fromkeys(entries))


def parse_skill_md(content: str, *, strict: bool = False) -> dict[str, Any]:
    """Parse a SKILL.md file into fields used by Skill creation and packaging."""
    content = content.removeprefix("\ufeff").lstrip()
    delimiters = list(re.finditer(r"(?m)^---[ \t]*\r?$", content))
    if delimiters and delimiters[0].start() == 0 and len(delimiters) >= 2:
        header = content[delimiters[0].end() : delimiters[1].start()]
        markdown = content[delimiters[1].end() :]
    else:
        if not content.startswith("---"):
            raise ValueError("Invalid SKILL.md format: missing YAML frontmatter")
        end = content.find("---", 3)
        if strict or end == -1:
            raise ValueError("Invalid SKILL.md format: missing closing '---' delimiter")
        header, markdown = content[3:end], content[end + 3 :]
    try:
        loader = _FrontmatterLoader(header)
        try:
            frontmatter = loader.get_single_data()
        finally:
            loader.dispose()
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("Invalid YAML in SKILL.md frontmatter") from exc
    if not isinstance(frontmatter, dict):
        raise ValueError("Invalid SKILL.md frontmatter: expected a YAML mapping")

    name = frontmatter.get("name")
    if name is None or name == "":
        raise ValueError("Missing required field 'name' in SKILL.md frontmatter")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,254}", name):
        raise ValueError("Invalid skill name in SKILL.md frontmatter")
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("Missing required field 'description' in SKILL.md frontmatter")

    result: dict[str, Any] = {
        "name": name,
        "description": description,
        "source": "user",
        "instructions": markdown.strip(),
    }
    metadata = frontmatter.get("metadata")
    if isinstance(metadata, dict):
        result["metadata"] = metadata
    if frontmatter.get("requires") is not None:
        result["requires"] = frontmatter["requires"]
    if "allowed-tools" in frontmatter:
        result["allowed_tools"] = _string_list(frontmatter["allowed-tools"], "allowed-tools")
    result["environment_dependencies"] = _string_list(
        frontmatter.get("environment-dependencies", []), "environment-dependencies"
    )
    return result
