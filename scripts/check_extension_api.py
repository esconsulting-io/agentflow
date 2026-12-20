"""Keep the extension API explicit and versioned (rulebook LAYER-3, roadmap C24).

1. Snapshot: every name in ``__all__`` of the public roots (``framework.extensions``, ``framework.extensions.api.*``,
   ``app.extension_api``, ``app.extension_artifacts``) is recorded in ``verification/extension_api_v1.json`` with its
   kind and, for callables and classes, its parameter shape. Any drift fails until ``--update`` records it, so every
   surface change is a reviewed snapshot diff (CODEOWNERS). A breaking change (a removed name, a changed kind, a
   removed or renamed parameter, a parameter that became required) is refused by ``--update`` unless
   ``EXTENSION_API_VERSION`` is above the snapshot's ``api_version``.
2. Public imports: Python in ``examples/`` and the ``python`` code blocks of the Markdown docs may import first-party
   code only from the public roots. Default deny; a few host-operator docs that show advanced host hooks are listed in
   ``ADVANCED_HOST_IMPORTS``, and docs written for Core contributors in ``CORE_CONTRIBUTOR_DOCS``, each with its reason.
3. No private re-exports: a public root may not import from a private module or import a private name (a dotted
   path with a ``_``-prefixed segment). Whatever a public root exports is a contract, so the module that defines it
   must not be named as if it were free to change.

    python scripts/check_extension_api.py            # check (also rules LAYER-3/api-snapshot, public-imports)
    python scripts/check_extension_api.py --update   # record additive surface changes in the snapshot
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
import importlib
import importlib.util
import inspect
import json
from pathlib import Path
import re
import sys
from typing import Any

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from framework.extensions.check_imports import PUBLIC_ROOTS, public_modules  # noqa: E402 - after the sys.path insert

SNAPSHOT_PATH = ROOT / "verification" / "extension_api_v1.json"
FIRST_PARTY = frozenset(
    {
        "agents",
        "app",
        "artifacts",
        "config",
        "connection_providers",
        "content_packs",
        "framework",
        "main",
        "migrations",
        "prompts",
        "tools",
    }
)
DOC_GLOBS = ("docs/**/*.md", "*.md", "examples/**/*.md")
EXAMPLE_GLOBS = ("examples/**/*.py",)
# (file, imported module) pairs that may import a non-public module, each with its reason. Shrink-only.
ADVANCED_HOST_IMPORTS: dict[tuple[str, str], str] = {}
# Docs written for Core contributors, not extension authors: their examples are Core code and import Core internals.
CORE_CONTRIBUTOR_DOCS: dict[str, str] = {
    "docs/engineering/": "the rulebook and rules-engine guides show Core code that rules accept or reject",
    "docs/api-errors.md": "Core raise sites import app.api_errors; its extension example uses app.extension_api",
    "docs/route-authorization.md": "SEC-2 route policies on Core's own routers; extensions do not declare Core routes",
}
_PY_BLOCK = re.compile(r"^```(?:python|py)[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)


# --- snapshot ---------------------------------------------------------------------------------------------------


def _params(obj: Any) -> list[str] | None:
    try:
        signature = inspect.signature(obj)
    except (TypeError, ValueError):
        return None
    shape = []
    for param in signature.parameters.values():
        optional = param.default is not inspect.Parameter.empty or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )
        shape.append(f"{param.name}:{param.kind.name.lower()}{'?' if optional else ''}")
    return shape


def describe(obj: Any) -> dict[str, Any]:
    if inspect.ismodule(obj):
        return {"kind": "module"}
    if inspect.isclass(obj):
        entry: dict[str, Any] = {"kind": "class"}
        # A model with a forward reference shows an empty constructor until its first use completes it.
        if issubclass(obj, BaseModel) and not obj.__pydantic_complete__:
            obj.model_rebuild()
        # Dataclass/pydantic constructors are part of the contract; plain classes report their __init__.
        params = _params(obj)
        if params is not None:
            entry["params"] = params
        return entry
    if inspect.iscoroutinefunction(obj):
        return {"kind": "async function", "params": _params(obj)}
    if callable(obj):
        params = _params(obj)
        return {"kind": "callable", **({"params": params} if params is not None else {})}
    return {"kind": "value", "type": type(obj).__name__}


def current_surface() -> dict[str, dict[str, Any]]:
    surface: dict[str, dict[str, Any]] = {}
    # The test kit exposes its inspection operations on the returned object.
    testing = importlib.import_module("framework.extensions.api.testing")
    result = testing.ExtensionCheckResult
    for target in (result.artifact_view, result.scope_levels, result.settings_section):
        surface[f"{testing.__name__}.ExtensionCheckResult.{target.__name__}"] = describe(target)
    for name in public_modules():
        module = importlib.import_module(name)
        exported = getattr(module, "__all__", None)
        if exported is None:
            raise SystemExit(f"{name} is a public extension root without __all__; declare its exports")
        for symbol in sorted(exported):
            surface[f"{name}.{symbol}"] = describe(getattr(module, symbol))
    api = importlib.import_module("framework.extensions").AgentFlowAPI()
    for group_name, group in inspect.getmembers(api):
        if group_name.startswith("_"):
            continue
        for method, target in inspect.getmembers(group, callable):
            if not method.startswith("_"):
                surface[f"framework.extensions.AgentFlowAPI.{group_name}.{method}"] = describe(target)
    return surface


def _api_version() -> int:
    return importlib.import_module("framework.extensions.contracts").EXTENSION_API_VERSION


def breaking_changes(old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]]) -> list[str]:
    problems = []
    for name, before in sorted(old.items()):
        after = new.get(name)
        if after is None:
            problems.append(f"{name}: removed")
            continue
        if after["kind"] != before["kind"]:
            problems.append(f"{name}: kind {before['kind']} -> {after['kind']}")
            continue
        old_params, new_params = before.get("params"), after.get("params")
        if old_params is None or new_params is None:
            continue
        new_by_name = {p.split(":")[0]: p for p in new_params}
        old_names = {p.split(":")[0] for p in old_params}
        for param in old_params:
            pname = param.split(":")[0]
            if pname not in new_by_name:
                problems.append(f"{name}: parameter {pname!r} removed")
            elif param.endswith("?") and not new_by_name[pname].endswith("?"):
                problems.append(f"{name}: parameter {pname!r} became required")
            elif param.split(":")[1].rstrip("?") != new_by_name[pname].split(":")[1].rstrip("?"):
                problems.append(f"{name}: parameter {pname!r} kind changed")
        for param in new_params:
            pname = param.split(":")[0]
            if pname not in old_names and not param.endswith("?"):
                problems.append(f"{name}: new required parameter {pname!r}")
    return problems


def load_snapshot() -> dict[str, Any]:
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def write_snapshot(surface: dict[str, dict[str, Any]], api_version: int) -> None:
    data = {
        "_comment": "Public extension API (rulebook LAYER-3). Generated by scripts/check_extension_api.py --update. "
        "Removing or breaking an entry needs a major EXTENSION_API_VERSION bump.",
        "api_version": api_version,
        "symbols": surface,
    }
    SNAPSHOT_PATH.write_text(json.dumps(data, indent=1, sort_keys=False) + "\n", encoding="utf-8")


# --- public imports in examples and docs --------------------------------------------------------------------------


def _is_public(module: str) -> bool:
    return any(module == root or module.startswith(root + ".") for root in PUBLIC_ROOTS)


def _sources(root: Path) -> Iterator[tuple[str, int, str]]:
    """(relative path, first line, Python source) for every example file and Markdown python block."""
    seen: set[Path] = set()
    for pattern in EXAMPLE_GLOBS:
        for path in sorted(root.glob(pattern)):
            seen.add(path)
            yield path.relative_to(root).as_posix(), 1, path.read_text(encoding="utf-8")
    for pattern in DOC_GLOBS:
        for path in sorted(root.glob(pattern)):
            if path in seen or any(part in {".venv", "node_modules", ".git"} for part in path.parts):
                continue
            if path.relative_to(root).as_posix().startswith(tuple(CORE_CONTRIBUTOR_DOCS)):
                continue
            seen.add(path)
            text = path.read_text(encoding="utf-8")
            for match in _PY_BLOCK.finditer(text):
                line = text.count("\n", 0, match.start(1)) + 1
                yield path.relative_to(root).as_posix(), line, match.group(1)


def private_imports(root: Path = ROOT) -> list[tuple[str, int, str]]:
    found = []
    for rel, offset, source in _sources(root):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue  # illustrative fragments (``...``, shell transcripts) are not Python programs
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                modules = [node.module]
            else:
                continue
            for module in modules:
                if module.split(".")[0] not in FIRST_PARTY or _is_public(module):
                    continue
                if rel.startswith("examples/") and module.split(".")[0] == _example_package(rel):
                    continue
                found.append((rel, offset + node.lineno - 1, module))
    return found


def _example_package(rel: str) -> str | None:
    parts = rel.split("/")
    return parts[2] if len(parts) > 3 else None


# --- checks (also rules LAYER-3/api-snapshot and LAYER-3/public-imports) --------------------------------------

PUBLIC_IMPORTS_FIX = (
    "Import from framework.extensions, framework.extensions.api.<capability>, app.extension_api or "
    "app.extension_artifacts; add what is missing to the extension API."
)
SNAPSHOT_FIX = "review the surface change, then run `python scripts/check_extension_api.py --update`."


def snapshot_problems(snapshot_path: Path = SNAPSHOT_PATH) -> list[str]:
    """How the live public surface differs from the snapshot; empty when they match."""
    surface = current_surface()
    version = _api_version()
    snapshot = (
        json.loads(snapshot_path.read_text(encoding="utf-8"))
        if snapshot_path.is_file()
        else {"api_version": version, "symbols": {}}
    )
    if surface == snapshot["symbols"] and version == snapshot["api_version"]:
        return []
    problems = [
        f"breaking change {problem} (needs a major EXTENSION_API_VERSION bump)"
        for problem in breaking_changes(snapshot["symbols"], surface)
    ]
    problems += [f"new public symbol {name}" for name in sorted(set(surface) - set(snapshot["symbols"]))]
    problems += [
        f"changed public symbol {name}"
        for name in sorted(surface)
        if name in snapshot["symbols"] and surface[name] != snapshot["symbols"][name]
    ]
    if version != snapshot["api_version"]:
        problems.append(f"api_version {snapshot['api_version']} -> {version}")
    return problems


def public_import_problems(root: Path = ROOT) -> list[tuple[str, int, str]]:
    """``(path, line, message)`` for each private first-party import in examples and docs, and stale allowances."""
    problems = []
    used_allowances = set()
    for rel, line, module in private_imports(root):
        allowance = next((k for k in ADVANCED_HOST_IMPORTS if k[0] == rel and _within(module, k[1])), None)
        if allowance is not None:
            used_allowances.add(allowance)
            continue
        problems.append((rel, line, f"{module} is not a public extension root"))
    for stale in sorted(set(ADVANCED_HOST_IMPORTS) - used_allowances):
        problems.append(("scripts/check_extension_api.py", 0, f"stale ADVANCED_HOST_IMPORTS entry {stale}; remove it"))
    return problems


# --- public roots do not re-export private modules (also rule LAYER-3/private-reexport) -----------------------


PRIVATE_REEXPORT_FIX = (
    "A public extension root imports only from modules and names that do not start with `_`; rename the defining "
    "module or symbol."
)


def _is_private_module(module: str) -> bool:
    return any(part.startswith("_") and not part.startswith("__") for part in module.split("."))


def imported_private_modules(source: str, package: str) -> list[tuple[int, str]]:
    """(line, module) for every import in ``source`` (a module of ``package``) of a private module or name."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            base = parts[: len(parts) - node.level + 1] if node.level else []
            origin = ".".join([*base, *([node.module] if node.module else [])])
            # ``from pkg import _private`` names a private submodule or symbol: just as private.
            modules = [origin, *(f"{origin}.{alias.name}" for alias in node.names if alias.name.startswith("_"))]
        else:
            continue
        found.extend((node.lineno, module) for module in modules if _is_private_module(module))
    return found


def private_reexports() -> list[tuple[str, int, str]]:
    """(file, line, imported module) for every public root that imports a ``_``-prefixed module or name."""
    found = []
    for name in public_modules():
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None:
            continue
        path = Path(spec.origin)
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        rel = path.relative_to(ROOT).as_posix()
        found.extend((rel, line, module) for line, module in imported_private_modules(path.read_text("utf-8"), package))
    return found


# --- main ---------------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update", action="store_true", help="record surface changes in the snapshot")
    args = parser.parse_args(argv)

    if args.update:
        surface = current_surface()
        version = _api_version()
        snapshot = load_snapshot() if SNAPSHOT_PATH.is_file() else {"api_version": version, "symbols": {}}
        breaking = breaking_changes(snapshot["symbols"], surface)
        if breaking and version <= snapshot["api_version"]:
            for problem in breaking:
                print(f"{SNAPSHOT_PATH.name}: LAYER-3 breaking change {problem}")
            print(
                "fix: keep the symbol (deprecate it) or bump EXTENSION_API_VERSION in "
                "framework/extensions/contracts.py "
                "and document the consumer migration in docs/extending.md."
            )
            return 1
        write_snapshot(surface, version)
        print(f"{SNAPSHOT_PATH.name}: {len(surface)} public symbols at api_version {version}")
        return 0

    failed = False
    snapshot_drift = snapshot_problems()
    for problem in snapshot_drift:
        failed = True
        print(f"{SNAPSHOT_PATH.name}: LAYER-3/api-snapshot {problem}")
    if snapshot_drift:
        print(f"fix: {SNAPSHOT_FIX}")
    for rel, line, message in public_import_problems():
        failed = True
        print(f"{rel}:{line} LAYER-3/public-imports {message}. {PUBLIC_IMPORTS_FIX}")
    for rel, line, module in private_reexports():
        failed = True
        print(f"{rel}:{line} LAYER-3/private-reexport {module} is private. {PRIVATE_REEXPORT_FIX}")
    if not failed:
        print("Extension API: public symbols match the snapshot; examples and docs import public roots.")
    return int(failed)


def _within(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


if __name__ == "__main__":
    raise SystemExit(main())
