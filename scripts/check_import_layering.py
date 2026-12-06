from __future__ import annotations

import argparse
import ast
from collections import deque
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_LOWER_LAYERS = ("framework", "tools")
_APP_LAYER = "app"
_CONTENT_LAYERS = frozenset({"agents", "tools", "artifacts", "prompts", "migrations"})
# These modules compose the distribution or bridge its migration history; they are not reusable engine leaves.
_CONTENT_ADAPTERS = frozenset(
    {
        "framework.extensions.alembic.env",
        "framework.extensions.migrations",
        "framework.first_party.brand.website",
        "framework.first_party.model_council",
        "framework.first_party.model_council.tool",
    }
)


def _first_party_modules(root: Path) -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for package_init in sorted(root.glob("*/__init__.py")):
        package_root = package_init.parent
        if package_root.name == "tests":
            continue
        for path in package_root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            parts = path.relative_to(root).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            modules[".".join(parts)] = path
    return modules


def _with_parent_packages(module: str) -> list[str]:
    parts = module.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


def _imported_modules(module: str, path: Path, known: dict[str, Path]) -> set[str]:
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


def _app_layer_paths(root: Path) -> list[list[str]]:
    known = _first_party_modules(root)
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


def _content_layer_edges(root: Path) -> set[tuple[str, str]]:
    known = _first_party_modules(root)
    edges = set()
    for module, path in known.items():
        if not module.startswith("framework."):
            continue
        if module in _CONTENT_ADAPTERS:
            continue
        targets = {
            target for target in _imported_modules(module, path, known) if target.split(".")[0] in _CONTENT_LAYERS
        }
        edges.update(
            (module, target) for target in targets if not any(other.startswith(target + ".") for other in targets)
        )
    return edges


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reject app-layer dependencies and new reusable-framework imports of bundled content."
    )
    parser.add_argument("--root", type=Path, default=_ROOT)
    args = parser.parse_args()
    for package in (*_LOWER_LAYERS, _APP_LAYER):
        if not (args.root / package / "__init__.py").is_file():
            parser.error(f"{args.root} is not an AgentFlow source tree; missing {package}/__init__.py")
    chains = _app_layer_paths(args.root)
    for chain in chains:
        print(
            f"AF001 {' -> '.join(chain)}. Move shared logic below app/; "
            "register app-owned worker entry points in app/job_runtimes.py."
        )
    content_edges = _content_layer_edges(args.root)
    baseline_path = args.root / "verification/import_layering_baseline.json"
    baseline = json.loads(baseline_path.read_text())
    allowed = {(edge["source"], edge["target"]) for edge in baseline}
    for source, target in sorted(content_edges - allowed):
        print(f"AF006 {source} -> {target}. Compose content through declared registries and package sources.")
    for source, target in sorted(allowed - content_edges):
        print(f"AF007 stale content baseline: {source} -> {target}. Remove the resolved exception.")
    if not chains and content_edges == allowed:
        print(f"Import layering passed; {len(allowed)} explicit legacy content edges remain.")
    return int(bool(chains) or content_edges != allowed)


if __name__ == "__main__":
    raise SystemExit(main())
