"""The framework and tool layers never reach the FastAPI app layer through the import graph.

The graph covers every first-party package in the repository and every import statement in each
module, including imports nested in functions and ``importlib.import_module`` calls with a literal
name, so deferring an import into a function body does not hide an edge.
"""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2]
_LOWER_LAYERS = ("framework", "tools")
_APP_LAYER = "app"


def _first_party_modules() -> dict[str, Path]:
    """Map each dotted module name of the repository's top-level packages to its source file."""
    modules: dict[str, Path] = {}
    for package_init in sorted(_ROOT.glob("*/__init__.py")):
        package_root = package_init.parent
        if package_root.name == "tests":
            continue
        for path in package_root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            parts = path.relative_to(_ROOT).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            modules[".".join(parts)] = path
    return modules


def _with_parent_packages(module: str) -> list[str]:
    """Importing ``a.b.c`` executes ``a`` and ``a.b`` first."""
    parts = module.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


def _imported_modules(module: str, path: Path, known: dict[str, Path]) -> set[str]:
    """Return the first-party modules ``module`` imports anywhere in its source.

    Imports are absolute (ruff TID bans relative imports), so each target names its module directly.
    """
    targets: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            targets.add(node.module)
            targets.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            targets.add(node.args[0].value)
    return {reached for target in targets for reached in _with_parent_packages(target) if reached in known} - {module}


def _app_layer_paths() -> list[list[str]]:
    """Breadth-first walk from every lower-layer module; return one import chain per reached app module."""
    known = _first_party_modules()
    edges = {module: _imported_modules(module, path, known) for module, path in known.items()}
    starts = [module for module in known if module.split(".")[0] in _LOWER_LAYERS]
    parent: dict[str, str | None] = dict.fromkeys(starts)
    queue = deque(starts)
    reached_app: list[str] = []
    while queue:
        module = queue.popleft()
        if module.split(".")[0] == _APP_LAYER:
            reached_app.append(module)
            continue
        for target in sorted(edges[module]):
            if target not in parent:
                parent[target] = module
                queue.append(target)
    chains = []
    for module in sorted(reached_app):
        chain = [module]
        while (previous := parent[chain[-1]]) is not None:
            chain.append(previous)
        chains.append(list(reversed(chain)))
    return chains


def test_framework_and_tools_never_reach_the_app_layer():
    """Fails when any framework/ or tools/ module imports app/, directly or through another package."""
    assert _app_layer_paths() == []


def test_graph_walk_detects_an_app_import(tmp_path, monkeypatch):
    """The walk reports an app import hidden inside a function body of a lower-layer module."""
    for package in ("framework", "app"):
        (tmp_path / package).mkdir()
        (tmp_path / package / "__init__.py").write_text("")
    (tmp_path / "app" / "endpoint.py").write_text("")
    (tmp_path / "framework" / "worker.py").write_text("def run():\n    from app.endpoint import handler\n")
    monkeypatch.setattr(f"{__name__}._ROOT", tmp_path)

    assert _app_layer_paths() == [["framework.worker", "app"], ["framework.worker", "app.endpoint"]]
