"""Domain-directory layering guard (Phase R follow-ups).

Companion to ``tests/test_layering_sandbox.py``. Pins the per-domain
import boundaries of the modular monolith that Phase R builds. The
sandbox is split intentionally is two layers of defense:

- **AST scan (this file)**: catches top-level ``import`` statements
  that reference forbidden prefixes; cheap, deterministic, and easy to
  read in PR diffs.
- **Subprocess runtime probe
  (``tests/test_runtime/test_runtime_self_sufficiency.py``)**: blocks
  imports at the meta-path / ``builtins.__import__`` level inside a
  fresh Python process; catches transitive imports through conftest,
  fixtures, and side-effecting module-level code that an AST scan
  cannot detect.

Both layers cover overlapping ground by design — redundancy is cheap
when one layer is silent on lazy imports (the runtime probe) and the
other on transitive function-local calls (the AST scan).

Scope of this guard
-------------------

Rules are added as the corresponding domain directories land:

- ``runtime/`` (Phase R-MVP)
- ``tools/`` (Phase R follow-ups — both F1: tools/policy and the
  filling PR that moves services/tool/, services/skill/, and
  skill_registry/ into the same domain)

Other domains (``enterprise/``, ``channel/``, ``studio/``, ``ops/``)
land in subsequent Phase R-complete PRs; each lands with its own rule
added here as a small, focused follow-up. Premature rules covering
directories that do not yet exist would be vacuous — the AST scan
would always pass, hiding the real layering risk until the domain
actually arrives and starts consuming forbidden imports.

Forbidden-prefix table
-----------------------

The same prefixes listed in
``tests/test_runtime/test_runtime_self_sufficiency.py::ALL_BLOCKED_PREFIXES``
apply here, minus the workspace wheels (which the AST scan has no
opinion on — those are caught only by the runtime probe). The table
below keeps the two files in sync by referencing a single source.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "hecate"
PACKAGES_ROOT = REPO_ROOT / "packages"

# In-main-package domain directories that have been established.
# Phase R-complete adds entries here as new domain directories land.
# The runtime domain left the main package: ``hecate.runtime`` (the
# compatibility shim) is removed and the engine lives in the workspace
# wheel, so the runtime scan follows the code home.
ESTABLISHED_DOMAINS: dict[str, Path] = {
    "runtime": PACKAGES_ROOT / "hecate-runtime" / "src" / "hecate_runtime",
    "tools": SRC_ROOT / "tools",
    "enterprise": SRC_ROOT / "enterprise",
    "channel": SRC_ROOT / "channel",
    "studio": SRC_ROOT / "studio",
    "ops": SRC_ROOT / "ops",
    # Platform-to-backend extension point (execution-backend-contract):
    # consumed only via core/composition and tests; the established domains
    # must not reach into it directly. ``contracts`` is deliberately NOT
    # registered - it is the shared vocabulary every domain may consume
    # (like ``models/``); its own cleanliness is guarded by
    # ``tests/test_execution/test_contract_purity.py``.
    "execution": SRC_ROOT / "execution",
}

# Note: cross-domain matching is keyed on ``ESTABLISHED_DOMAINS`` with the
# scanned domain passed per call (see ``_is_other_domain_import``). The
# former ``OTHER_DOMAINS`` tuple (bare-prefix match, minus the scanned
# domain) never matched fully-qualified imports and silently disabled every
# in-domain rule; ``services`` was dropped along with it (F3 landed in #119).


def _iter_py(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _module_level_imports(path: Path) -> list[tuple[int, str]]:
    """Return ``(line, module)`` pairs for top-level imports only.

    Function-local, ``if TYPE_CHECKING:``, and ``try / except ImportError``
    imports are not unconditional — they are invisible to runtime and
    therefore allowed (the engine's only sandbox reference is
    TYPE_CHECKING-only; the equivalent carve-out applies here).
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[tuple[int, str]] = []

    def _visit(node: ast.AST, top_level: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ImportFrom):
                mod = child.module or ""
                if top_level:
                    hits.append((child.lineno, mod))
            elif isinstance(child, ast.Import):
                for alias in child.names:
                    if top_level:
                        hits.append((child.lineno, alias.name))
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                _visit(child, top_level=False)
            elif isinstance(child, ast.If | ast.Try):
                # `if TYPE_CHECKING:` guards are type-only; a top-level
                # `if` / `try` still encloses the import — either way
                # the import is not unconditional, so treat as lazy.
                _visit(child, top_level=False)
            else:
                _visit(child, top_level=top_level)

    _visit(tree, top_level=True)
    return hits


def _is_other_domain_import(module: str, own_domain: str) -> str | None:
    """Return the domain prefix if ``module`` imports a domain other than ``own_domain``.

    In-repo imports are fully qualified (``hecate.ops.alerts.service``),
    so the ``hecate.`` package prefix is stripped before matching — a
    bare-prefix comparison never matches and silently disables every
    in-domain rule. Self-imports (``ops.*`` inside ``ops/``) are allowed;
    the AST scan only flags cross-domain references. ``runtime`` is the
    engine layer — every domain consumes it at module level, so it is
    only ever flagged inside the runtime scan itself.
    """
    prefix = module.removeprefix("hecate.").split(".")[0]
    if prefix not in ESTABLISHED_DOMAINS or prefix == own_domain or prefix == "runtime":
        return None
    return prefix


class TestOtherDomainImportMatcher:
    """Regression: fully-qualified imports must be flagged (guard was a no-op)."""

    def test_fully_qualified_other_domain_import_is_flagged(self) -> None:
        assert _is_other_domain_import("hecate.ops.alerts.service", "channel") == "ops"
        assert _is_other_domain_import("hecate.studio.session_lock", "channel") == "studio"
        assert _is_other_domain_import("hecate.tools.tool.registry", "channel") == "tools"

    def test_bare_domain_prefix_is_still_flagged(self) -> None:
        assert _is_other_domain_import("ops.audit", "studio") == "ops"
        assert _is_other_domain_import("ops", "tools") == "ops"

    def test_self_imports_are_allowed(self) -> None:
        assert _is_other_domain_import("hecate.ops.alerts.service", "ops") is None
        assert _is_other_domain_import("hecate.tools.tool.registry", "tools") is None

    def test_core_runtime_and_external_modules_pass(self) -> None:
        assert _is_other_domain_import("hecate.core.deps", "tools") is None
        # runtime is the engine layer — consumable by every domain.
        assert _is_other_domain_import("hecate_runtime.eventstore", "studio") is None
        assert _is_other_domain_import("hecate.models.alert", "ops") is None
        assert _is_other_domain_import("fastapi", "ops") is None


class TestToolsDomainNeverImportsOtherDomains:
    """The tools/ domain sees only its own abstractions and core."""

    def test_tools_tree_has_no_other_domain_imports(self) -> None:
        bad: list[str] = []
        for path in _iter_py(ESTABLISHED_DOMAINS["tools"]):
            for lineno, module in _module_level_imports(path):
                other = _is_other_domain_import(module, "tools")
                if other is not None:
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, "tools/ must not import other domain directories at module level; found:\n" + "\n".join(bad)


class TestRuntimeDomainNeverImportsBlockedPrefixes:
    """The runtime engine (the ``hecate-runtime`` wheel).

    The runtime sees only core, not other in-main-package domains or any
    workspace wheel. This is a stricter version of the runtime
    self-sufficiency probe (AST catches import statements at source,
    the subprocess probe catches transitive / runtime instances).
    """

    def test_runtime_tree_has_no_other_domain_imports(self) -> None:
        bad: list[str] = []
        for path in _iter_py(ESTABLISHED_DOMAINS["runtime"]):
            for lineno, module in _module_level_imports(path):
                other = _is_other_domain_import(module, "runtime")
                if other is not None:
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "runtime/ must not import other in-main-package domain directories "
            "at module level; found:\n" + "\n".join(bad)
        )


class TestRuntimeWheelsNeverImportTheApplication:
    """Standalone runtime/Runner wheels never reach into the main app.

    The acceptance scan covers static, in-function and TYPE_CHECKING
    imports: any ``hecate.<module>`` reference is the application package
    (including the retired ``hecate.runtime`` shim). Sibling wheels
    (``hecate_governance``, ``hecate_durable``, ...) are underscore names,
    not ``hecate.`` modules.
    """

    def test_runtime_and_runner_wheels_have_no_app_imports(self) -> None:
        import ast

        bad: list[str] = []
        for root in ("packages/hecate-runtime/src", "packages/hecate-runner/src"):
            for path in _iter_py(REPO_ROOT / root):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    module: str | None = None
                    if isinstance(node, ast.ImportFrom):
                        module = node.module or ""
                    elif isinstance(node, ast.Import):
                        module = node.names[0].name
                    if module is not None and (module == "hecate" or module.startswith("hecate.")):
                        rel = path.relative_to(REPO_ROOT)
                        bad.append(f"{rel}:line {node.lineno}: {module}")
        assert not bad, (
            "the runtime and runner wheels must never import the application "
            "package (static, in-function or TYPE_CHECKING); found:\n" + "\n".join(bad)
        )


class TestSiblingPackagesAndOtherDomainsNeverImportTools:
    """Workspace wheels must not import tools/ directly.

    Cross-domain edges go through core, not sideways. This rule is
    practical only after the tools/ domain has enough surface area
    (the F1 policy pipeline alone was too small to be meaningful; the
    filling PR adds registry/builtin/cache/search/shell_*/skill_*/
    skill_registry_*) to make a worthwhile guard.

    Other in-main-package domains are not yet enforced (only tools and
    runtime exist today). When enterprise/channel/studio/ops land in
    subsequent PRs, this rule naturally extends — a workspace wheel
    that imports any ``hecate.<domain>.*`` at module level is a
    cross-edge violation regardless of which domain it picks.
    """

    def test_no_workspace_wheel_imports_tools(self) -> None:
        bad: list[str] = []
        for path in _iter_py(PACKAGES_ROOT):
            for lineno, module in _module_level_imports(path):
                if module == "hecate.tools" or module.startswith("hecate.tools."):
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "workspace wheels must not import hecate.tools.* — tools/ is a "
            "main-package domain and core is the only allowed consumer. "
            "Found:\n" + "\n".join(bad)
        )


class TestEnterpriseDomainNeverImportsOtherDomains:
    """The enterprise/ domain sees only its own abstractions and core."""

    def test_enterprise_tree_has_no_other_domain_imports(self) -> None:
        bad: list[str] = []
        for path in _iter_py(ESTABLISHED_DOMAINS["enterprise"]):
            for lineno, module in _module_level_imports(path):
                other = _is_other_domain_import(module, "enterprise")
                if other is not None:
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, "enterprise/ must not import other domain directories at module level; found:\n" + "\n".join(
            bad
        )


class TestSiblingPackagesAndOtherDomainsNeverImportEnterprise:
    """enterprise/ is the special-case domain where workspace imports are expected.

    Unlike tools/ (where the rule is "no workspace may import the domain"),
    enterprise/ exists precisely so that workspace packages can implement
    its interfaces: ``hecate_enterprise.auth.*`` imports
    ``hecate.enterprise.auth.provider`` (the ``AuthProvider`` ABC) to
    declare its concrete SSO providers; ``hecate_enterprise.vault.*``
    imports ``hecate.enterprise.vault.provider`` for the ``SecretProvider``
    ABC. These imports are by design — they are the protocol seam.

    The rule here is the *inverse* of tools/: workspace wheels *may*
    import the enterprise/ domain, but only ``hecate_enterprise`` (the
    protocol-implementer). Other workspace packages
    (``hecate.ops``, ``hecate_llm``, ``hecate_memory``, channel plugins,
    etc.) have no business reaching into the enterprise/ domain and
    must stay out.
    """

    def test_only_hecate_enterprise_may_import_enterprise(self) -> None:
        bad: list[str] = []
        for path in _iter_py(PACKAGES_ROOT):
            for lineno, module in _module_level_imports(path):
                if not (module == "hecate.enterprise" or module.startswith("hecate.enterprise.")):
                    continue
                rel = path.relative_to(REPO_ROOT)
                if rel.as_posix().startswith("packages/hecate-enterprise/"):
                    continue
                bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "Only packages/hecate-enterprise/ may import hecate.enterprise.* "
            "(it implements the AuthProvider / SecretProvider ABCs). Other "
            "workspace wheels must stay out of the enterprise/ domain. "
            "Found:\n" + "\n".join(bad)
        )


class TestChannelDomainNeverImportsOtherDomains:
    """The channel/ domain sees only its own abstractions and core."""

    def test_channel_tree_has_no_other_domain_imports(self) -> None:
        bad: list[str] = []
        for path in _iter_py(ESTABLISHED_DOMAINS["channel"]):
            for lineno, module in _module_level_imports(path):
                other = _is_other_domain_import(module, "channel")
                if other is not None:
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, "channel/ must not import other domain directories at module level; found:\n" + "\n".join(bad)


class TestSiblingPackagesAndOtherDomainsNeverImportChannel:
    """Workspace wheels must not import channel/ directly.

    Same shape as ``TestSiblingPackagesAndOtherDomainsNeverImportTools``.
    ``packages/hecate-channel-{slack,feishu}`` *do* ship in
    ``packages/channels/`` and they legitimately subclass
    ``hecate.channel.adapter.ChannelBase`` and import
    ``hecate.channel.im.*`` types — but the cross-edge seam goes
    through the entry-point group ``hecate.channel_providers`` (PR5a),
    not through direct imports. The plugins import
    ``ChannelBase`` etc. via ``TYPE_CHECKING`` so this AST scan
    naturally allows the protocol-implementers while flagging
    anything that reaches into the *runtime* modules of channel/
    (im.message_bus, gateway.session, a2a.*).
    """

    def test_no_workspace_wheel_imports_channel(self) -> None:
        bad: list[str] = []
        for path in _iter_py(PACKAGES_ROOT):
            for lineno, module in _module_level_imports(path):
                if not (module == "hecate.channel" or module.startswith("hecate.channel.")):
                    continue
                rel = path.relative_to(REPO_ROOT)
                # Plugin channel packages (hecate-channel-*) are the
                # protocol-implementers — they import ChannelBase and
                # channel types by design. Allow them.
                if rel.as_posix().startswith("packages/channels/"):
                    continue
                # Other workspace wheels have no business reaching
                # into channel/ at module level.
                bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "workspace wheels (other than packages/channels/* plugin "
            "packages) must not import hecate.channel.* — channel/ is a "
            "main-package domain and core is the only allowed consumer. "
            "Found:\n" + "\n".join(bad)
        )


class TestStudioDomainNeverImportsOtherDomains:
    """The studio/ domain sees only its own abstractions and core."""

    def test_studio_tree_has_no_other_domain_imports(self) -> None:
        bad: list[str] = []
        for path in _iter_py(ESTABLISHED_DOMAINS["studio"]):
            for lineno, module in _module_level_imports(path):
                other = _is_other_domain_import(module, "studio")
                if other is not None:
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, "studio/ must not import other domain directories at module level; found:\n" + "\n".join(bad)


class TestSiblingPackagesAndOtherDomainsNeverImportStudio:
    """Workspace wheels must not import studio/ directly.

    Same shape as the tools/ and channel/ rules: studio is a pure
    authoring domain whose content (workflows, multi-agent patterns,
    meta-agents, JSON templates) lives entirely in core. No workspace
    package implements a studio interface, so the rule is strict —
    zero workspace-wheel imports allowed.
    """

    def test_no_workspace_wheel_imports_studio(self) -> None:
        bad: list[str] = []
        for path in _iter_py(PACKAGES_ROOT):
            for lineno, module in _module_level_imports(path):
                if not (module == "hecate.studio" or module.startswith("hecate.studio.")):
                    continue
                rel = path.relative_to(REPO_ROOT)
                # hecate-llm subclasses CircuitBreaker from
                # studio.validation.retry_policy — protocol-implementer
                # pattern, same as enterprise. Allow-list.
                if rel.as_posix().startswith("packages/hecate-llm/"):
                    continue
                bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "workspace wheels (other than packages/hecate-llm/) must "
            "not import hecate.studio.* — studio/ is a main-package "
            "authoring domain. hecate-llm is allowed because its "
            "circuit breaker subclasses the ABC in "
            "studio.validation.retry_policy. Found:\n" + "\n".join(bad)
        )


class TestOpsDomainNeverImportsOtherDomains:
    """The ops/ domain sees only its own abstractions and core."""

    def test_ops_tree_has_no_other_domain_imports(self) -> None:
        bad: list[str] = []
        for path in _iter_py(ESTABLISHED_DOMAINS["ops"]):
            for lineno, module in _module_level_imports(path):
                other = _is_other_domain_import(module, "ops")
                if other is not None:
                    rel = path.relative_to(REPO_ROOT)
                    bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, "ops/ must not import other domain directories at module level; found:\n" + "\n".join(bad)


class TestSiblingPackagesAndOtherDomainsNeverImportOps:
    """Workspace wheels must not import ops/ directly.

    Same shape as the studio/ rule: ops/ is a pure platform-management
    domain. No workspace package implements an ops interface, so the
    rule is strict — zero workspace-wheel imports allowed.

    Note: ops/ is the sixth and final domain in Phase R-complete.
    Once this rule lands there are no remaining placeholder
    ``TestFutureSiblingRulePlaceholder`` rules to replace; if a
    seventh domain appears, restore the placeholder here.
    """

    def test_no_workspace_wheel_imports_ops(self) -> None:
        bad: list[str] = []
        for path in _iter_py(PACKAGES_ROOT):
            for lineno, module in _module_level_imports(path):
                if not (module == "hecate.ops" or module.startswith("hecate.ops.")):
                    continue
                rel = path.relative_to(REPO_ROOT)
                # hecate_enterprise imports cost / quota via core ops
                # to compute budget consumption — a legitimate cross-
                # edge use of the management plane, analogous to how
                # the enterprise rule allows hecate_enterprise to
                # import the enterprise/ domain for the AuthProvider
                # ABC.
                if rel.as_posix().startswith("packages/hecate-enterprise/"):
                    continue
                bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "workspace wheels (other than packages/hecate-enterprise/) "
            "must not import hecate.ops.* — ops/ is a main-package "
            "management domain. hecate-enterprise is allowed because "
            "its budget service consumes cost + quota from core. "
            "Found:\n" + "\n".join(bad)
        )


class TestDeploymentRegistryTablesAreExecutionOwned:
    """The step4 registration tables have a single writer: the execution domain.

    ``hecate.models.agent_deployment``, ``hecate.models.agent_principal``,
    ``hecate.models.task``, ``hecate.models.run``,
    ``hecate.models.standalone_enrollment`` and
    ``hecate.models.conversation_link`` are written only by
    ``hecate.execution`` registry services (plan step4: "Deployment 与
    principal 的登记经过唯一应用服务写入;其他域不得直接写这两张表或并行
    维护同义映射"; the task-run tables follow the same rule). The AST
    import-face scan mirrors the W1—W3 sampling method from the platform
    baseline: any import of model modules or aggregate model names from outside
    ``hecate/execution/`` (besides the ``models`` package itself) is a
    violation — reads also go through the registry so workspace isolation
    and audit stay in one place. Alembic revisions and tests are exempt
    (they legitimately touch the schema).
    """

    _REGISTRY_MODEL_MODULES = (
        "hecate.models.agent_deployment",
        "hecate.models.agent_principal",
        "hecate.models.task",
        "hecate.models.run",
        "hecate.models.standalone_enrollment",
        "hecate.models.conversation_link",
    )

    @classmethod
    def _registry_imports(cls, source: str) -> list[tuple[int, str]]:
        names = {
            "AgentPrincipalModel",
            "AgentDeploymentModel",
            "TaskModel",
            "RunModel",
            "StandaloneEnrollmentModel",
            "ConversationTaskLinkModel",
            "agent_principal",
            "agent_deployment",
            "task",
            "run",
            "standalone_enrollment",
            "conversation_link",
        }
        found = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in cls._REGISTRY_MODEL_MODULES:
                        found.append((node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom) and (
                node.module in cls._REGISTRY_MODEL_MODULES
                or (
                    node.module == "hecate.models"
                    and any(alias.name in names or alias.name == "*" for alias in node.names)
                )
            ):
                found.append((node.lineno, node.module or ""))
        return found

    def test_guard_catches_lazy_and_reexported_models(self) -> None:
        source = "def register():\n    from hecate.models import RunModel\n    import hecate.models.task\n"
        assert len(self._registry_imports(source)) == 2

    def test_only_execution_domain_imports_registry_models(self) -> None:
        bad: list[str] = []
        for path in _iter_py(SRC_ROOT):
            rel = path.relative_to(REPO_ROOT).as_posix()
            # models/ owns the class definitions; execution/ owns the reads
            # and writes. Everything else in src/hecate must stay out.
            if rel.startswith("src/hecate/models/") or rel.startswith("src/hecate/execution/"):
                continue
            for lineno, module in self._registry_imports(path.read_text(encoding="utf-8")):
                bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "task/run/enrollment/link tables are single-writer tables owned "
            "by the execution registry — import them only from hecate.execution "
            "(models package exempt). Found:\n" + "\n".join(bad)
        )

    def test_no_workspace_wheel_imports_registry_models(self) -> None:
        bad: list[str] = []
        for path in _iter_py(PACKAGES_ROOT):
            for lineno, module in self._registry_imports(path.read_text(encoding="utf-8")):
                rel = path.relative_to(REPO_ROOT)
                bad.append(f"{rel}:line {lineno}: from {module} import ...")
        assert not bad, (
            "workspace wheels must not import the registry model "
            "modules; registration flows through hecate.execution services. "
            "Found:\n" + "\n".join(bad)
        )


class TestSharedExecutionAssemblyBoundary:
    """The shared execution assembly (step5a) must stay platform-agnostic.

    ``hecate_runtime/execution_service.py`` is the shared assembly home in
    the standalone ``hecate-runtime`` wheel (the graph-era
    ``execution_assembly`` retired with the stack in M1-T2), so unlike the
    domain-level rules above — which only police module-level imports —
    this boundary scans EVERY import site in the file, including
    function-local lazy imports. Studio, the ORM models, and SQLAlchemy
    must never appear in its import closure; platform definition
    resolution belongs to the platform adapter.
    """

    ASSEMBLY_MODULE = PACKAGES_ROOT / "hecate-runtime" / "src" / "hecate_runtime" / "execution_service.py"
    FORBIDDEN_PREFIXES = ("hecate.studio", "hecate.models", "sqlalchemy")

    def _all_import_modules(self, path: Path) -> list[tuple[int, str]]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hits: list[tuple[int, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                hits.append((node.lineno, node.module or ""))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    hits.append((node.lineno, alias.name))
        return hits

    def test_assembly_imports_no_platform_modules(self) -> None:
        bad: list[str] = []
        for lineno, module in self._all_import_modules(self.ASSEMBLY_MODULE):
            if any(module == p or module.startswith(p + ".") for p in self.FORBIDDEN_PREFIXES):
                bad.append(f"line {lineno}: {module}")
        assert not bad, (
            "the shared execution assembly must not import studio, ORM models, "
            "or sqlalchemy at ANY import site (plan step5a: platform queries "
            "stay in the platform adapter); found:\n" + "\n".join(bad)
        )

    def test_assembly_signatures_carry_no_session(self) -> None:
        """Mechanical criterion: no assembly callable takes a DB session."""
        tree = ast.parse(self.ASSEMBLY_MODULE.read_text(encoding="utf-8"))
        offenders: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
                continue
            for arg in [*node.args.args, *node.args.kwonlyargs]:
                ann = ast.unparse(arg.annotation) if arg.annotation else ""
                if "AsyncSession" in ann or ann.split("[")[0].split(".")[-1] == "Session":
                    offenders.append(f"{node.name}:{arg.arg}")
        assert not offenders, f"assembly callables must not take DB sessions: {offenders}"


class TestLegacyRuntimeNamespaceRemoved:
    """The ``hecate.runtime`` compatibility shim is gone (M1-T2).

    Surviving consumers import ``hecate_runtime`` directly; the forwarding
    namespace must stay absent from both the source tree and the
    importable package surface. The deletion round for the graph modules
    extends this class with the graph-module and Graph-DSL absence checks.
    """

    def test_shim_directory_is_gone(self) -> None:
        assert not (SRC_ROOT / "runtime").exists(), "src/hecate/runtime/ must be removed with the shim migration"

    def test_namespace_is_not_importable(self) -> None:
        import importlib.util

        assert importlib.util.find_spec("hecate.runtime") is None, "hecate.runtime must not resolve after shim removal"

    def test_graph_kernel_modules_are_gone(self) -> None:
        """The graph execution stack left the runtime wheel source (M1-T2)."""
        retired = (
            "pregel",
            "compiler",
            "channel",
            "checkpoint",
            "scheduler",
            "optimization",
            "node_cache",
            "routing",
            "worker",
            "workers",
            "replay",
            "dynamic_orchestration",
            "dynamic_types",
            "workflow_tool",
            "eventbus",
            "conflict",
            "execution_assembly",
        )
        runtime_root = PACKAGES_ROOT / "hecate-runtime" / "src" / "hecate_runtime"
        present = [name for name in retired if (runtime_root / f"{name}.py").exists() or (runtime_root / name).is_dir()]
        assert not present, f"graph kernel modules still in the runtime wheel: {present}"

    def test_graph_dsl_schema_is_gone(self) -> None:
        """Both Graph DSL schema copies are removed with the DSL."""
        candidates = [
            PACKAGES_ROOT / "hecate-runtime" / "src" / "hecate_runtime" / "graph-dsl.schema.json",
            REPO_ROOT / "schemas" / "graph-dsl.schema.json",
        ]
        left = [str(path.relative_to(REPO_ROOT)) for path in candidates if path.exists()]
        assert not left, f"Graph DSL schema still present: {left}"
