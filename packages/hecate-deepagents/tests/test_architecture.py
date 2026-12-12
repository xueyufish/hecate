"""Architecture boundary: the adapter stays framework- and platform-isolated.

Dependency rules (M2-T1a):

- ``hecate_deepagents`` may import ``hecate_runtime`` and third-party
  frameworks, never the ``hecate`` main application or ``hecate_runner``.
- ``hecate_runtime`` (the kernel wheel) must not import ``hecate_deepagents``.

The scan is AST-based (mirrors ``tests/test_layering_domain.py``) so lazy
imports inside functions are caught too.
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE_SRC = Path(__file__).resolve().parents[1] / "src" / "hecate_deepagents"
RUNTIME_SRC = Path(__file__).resolve().parents[3] / "packages" / "hecate-runtime" / "src" / "hecate_runtime"

FORBIDDEN_IN_ADAPTER_PREFIXES = ("hecate", "hecate_runner")
FORBIDDEN_IN_RUNTIME_PREFIXES = ("hecate_deepagents",)


def _imported_root_modules(source_root: Path) -> set[str]:
    """Every first-party root module name imported anywhere under the tree."""
    roots: set[str] = set()
    for path in source_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                roots.add(node.module.split(".")[0])
    return roots


def test_adapter_never_imports_the_main_app_or_runner() -> None:
    imported = _imported_root_modules(PACKAGE_SRC)
    first_party = {
        name for name in imported if any(name.startswith(prefix) for prefix in FORBIDDEN_IN_ADAPTER_PREFIXES)
    }
    allowed = {"hecate_runtime", "hecate_deepagents"}  # kernel contracts + self-references
    assert first_party <= allowed, f"unexpected first-party imports: {sorted(first_party - allowed)}"


def test_runtime_kernel_never_imports_the_adapter() -> None:
    imported = _imported_root_modules(RUNTIME_SRC)
    violations = {name for name in imported if any(name.startswith(prefix) for prefix in FORBIDDEN_IN_RUNTIME_PREFIXES)}
    assert violations == set(), f"hecate_runtime must not import the adapter: {sorted(violations)}"


def test_adapter_package_declares_no_platform_dependency() -> None:
    pyproject = PACKAGE_SRC.parent.parent / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    for forbidden in ('hecate"', "hecate-runner", "hecate_runner"):
        assert forbidden not in text.split("[project.optional-dependencies]")[0], forbidden
