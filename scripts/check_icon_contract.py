from __future__ import annotations

import argparse
import ast
from collections.abc import Iterable
from pathlib import Path
import runpy

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

_ROOT = Path(__file__).resolve().parents[1]
_PYTHON_ROOTS = (
    "agents",
    "app",
    "artifacts",
    "config",
    "connection_providers",
    "content_packs",
    "examples",
    "framework",
    "toolkits",
    "tools",
)
_YAML_ROOTS = ("content_packs", "examples", "knowledge_bases")
_YAML_NULL = "tag:yaml.org,2002:null"


def _literal_strings(node: ast.AST) -> Iterable[tuple[str, int]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value, node.lineno
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _literal_strings(value)
    elif isinstance(node, ast.IfExp):
        yield from _literal_strings(node.body)
        yield from _literal_strings(node.orelse)
    elif isinstance(node, ast.Call):
        for keyword in node.keywords:
            if keyword.arg == "default":
                yield from _literal_strings(keyword.value)


def _target_is_icon(target: ast.AST) -> bool:
    if isinstance(target, ast.Name):
        return target.id == "icon" or target.id.endswith(("_ICON", "_icon"))
    if isinstance(target, ast.Attribute):
        return target.attr == "icon"
    return False


def _python_icon_literals(tree: ast.Module) -> Iterable[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "icon":
                    yield from _literal_strings(keyword.value)

        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "icon":
                    yield from _literal_strings(value)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            positional_args = [*node.args.posonlyargs, *node.args.args]
            default_args = positional_args[-len(node.args.defaults) :] if node.args.defaults else []
            for argument, default in zip(default_args, node.args.defaults, strict=True):
                if argument.arg == "icon":
                    yield from _literal_strings(default)
            for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
                if argument.arg == "icon" and default is not None:
                    yield from _literal_strings(default)

        if (
            isinstance(node, ast.Assign)
            and any(_target_is_icon(target) for target in node.targets)
            or isinstance(node, ast.AnnAssign)
            and _target_is_icon(node.target)
            and node.value is not None
        ):
            yield from _literal_strings(node.value)


def _yaml_icon_literals(node: Node, visited: set[int]) -> Iterable[tuple[str, int]]:
    if id(node) in visited:
        return
    visited.add(id(node))
    if isinstance(node, MappingNode):
        for key, value in node.value:
            if (
                isinstance(key, ScalarNode)
                and key.value == "icon"
                and isinstance(value, ScalarNode)
                and value.tag != _YAML_NULL
            ):
                yield value.value, value.start_mark.line + 1
            yield from _yaml_icon_literals(value, visited)
    elif isinstance(node, SequenceNode):
        for value in node.value:
            yield from _yaml_icon_literals(value, visited)


def _producer_icons(root: Path) -> Iterable[tuple[str, int, str]]:
    for directory in _PYTHON_ROOTS:
        for path in sorted((root / directory).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for icon, line in _python_icon_literals(tree):
                yield str(path.relative_to(root)), line, icon
    for directory in _YAML_ROOTS:
        for path in sorted((root / directory).rglob("*")):
            if path.suffix not in {".yaml", ".yml"}:
                continue
            for document in yaml.compose_all(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader):
                if document is not None:
                    for icon, line in _yaml_icon_literals(document, set()):
                        yield str(path.relative_to(root)), line, icon


def main() -> int:
    parser = argparse.ArgumentParser(description="Reject bundled icon metadata outside the UI icon wire contract.")
    parser.add_argument("--root", type=Path, default=_ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    contract = root / "framework/ui_icon_contract.py"
    if not contract.is_file():
        parser.error(f"{root} is not an AgentFlow source tree; missing framework/ui_icon_contract.py")
    approved = runpy.run_path(str(contract))["UI_ICON_KEYS"]
    findings = sorted({finding for finding in _producer_icons(root) if finding[2] not in approved})
    for path, line, icon in findings:
        print(
            f"{path}:{line}: AF003 unsupported icon {icon!r}. Fix the producer to emit an exact UI_ICON_KEYS key "
            "from framework/ui_icon_contract.py; never normalize or alias it."
        )
    if not findings:
        print("Icon producer contract passed.")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
