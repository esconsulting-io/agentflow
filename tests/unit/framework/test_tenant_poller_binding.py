"""Every per-tenant poller runs its work inside ``tenant_context(tenant)`` (SEC-3).

``run_per_tenant_poller`` binds the tenant itself unless a poller sets ``bind_tenant_context=False``
(``test_worker_supervision`` covers that path). A poller that opts out must bind the tenant it was handed, in its
own body or in the function it delegates to. Without the binding its DB and cache access falls back to the
configured tenant in configured mode and fails in context mode. This reads the source, so it runs in milliseconds.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCE_ROOTS = ("app", "framework")


@dataclass(frozen=True)
class _Module:
    path: Path
    tree: ast.Module

    def function(self, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef | None:
        for node in self.tree.body:
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
                return node
        return None

    def imported(self, name: str) -> tuple[str, str] | None:
        """``(module, attribute)`` for ``from module import attribute [as name]``, or ``(module, "")`` for a module."""
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    if (alias.asname or alias.name) == name:
                        submodule = f"{node.module}.{alias.name}"
                        return (submodule, "") if _module_path(submodule) else (node.module, alias.name)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if (alias.asname or alias.name) == name:
                        return alias.name, ""
        return None


def _module_path(dotted: str) -> Path | None:
    path = ROOT.joinpath(*dotted.split(".")).with_suffix(".py")
    return path if path.is_file() else None


def _load(path: Path) -> _Module:
    return _Module(path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))


def _resolve(module: _Module, target: ast.expr) -> tuple[_Module, ast.AsyncFunctionDef | ast.FunctionDef] | None:
    """The definition a ``poll=`` value or a call names: a local function, an imported one, or ``module.function``."""
    if isinstance(target, ast.Name):
        local = module.function(target.id)
        if local is not None:
            return module, local
        origin = module.imported(target.id)
        if origin and origin[1] and (path := _module_path(origin[0])):
            other = _load(path)
            found = other.function(origin[1])
            return (other, found) if found else None
        return None
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        origin = module.imported(target.value.id)
        if origin and not origin[1] and (path := _module_path(origin[0])):
            other = _load(path)
            found = other.function(target.attr)
            return (other, found) if found else None
    return None


def _binds_its_tenant(function: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    tenant = function.args.args[0].arg if function.args.args else None
    for node in ast.walk(function):
        if isinstance(node, ast.AsyncWith):
            for item in node.items:
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "tenant_context"
                    and call.args
                    and isinstance(call.args[0], ast.Name)
                    and call.args[0].id == tenant
                ):
                    return True
    return False


def _delegate_binds(module: _Module, function: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    """One hop: the poller passes its tenant straight to a function that binds it."""
    tenant = function.args.args[0].arg if function.args.args else None
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == tenant
        ):
            resolved = _resolve(module, node.func)
            if resolved is not None and _binds_its_tenant(resolved[1]):
                return True
    return False


def _self_binding_pollers() -> list[tuple[_Module, ast.Call]]:
    found = []
    for root in SOURCE_ROOTS:
        for path in sorted((ROOT / root).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "PerTenantPoller(" not in source or "bind_tenant_context=False" not in source:
                continue
            module = _Module(path, ast.parse(source, filename=str(path)))
            for node in ast.walk(module.tree):
                if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "PerTenantPoller"):
                    continue
                keywords = {keyword.arg: keyword.value for keyword in node.keywords}
                bind = keywords.get("bind_tenant_context")
                if isinstance(bind, ast.Constant) and bind.value is False:
                    found.append((module, node))
    return found


def test_the_guard_finds_the_self_binding_pollers():
    # The outbox, financial projection, MCP token, MCP projection and funder recovery pollers bind their own tenant.
    assert len(_self_binding_pollers()) >= 5


def test_every_poller_that_skips_the_supervisor_binding_binds_its_own_tenant():
    unbound = []
    for module, call in _self_binding_pollers():
        poll = next(keyword.value for keyword in call.keywords if keyword.arg == "poll")
        resolved = _resolve(module, poll)
        where = f"{module.path.relative_to(ROOT)}:{call.lineno}"
        if resolved is None:
            unbound.append(f"{where}: cannot resolve poll={ast.unparse(poll)}")
        elif not (_binds_its_tenant(resolved[1]) or _delegate_binds(*resolved)):
            unbound.append(f"{where}: {resolved[1].name} never enters tenant_context(<its tenant>)")
    assert not unbound, "Pollers with bind_tenant_context=False must bind their tenant:\n" + "\n".join(unbound)
