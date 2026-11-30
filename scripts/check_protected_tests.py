from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_CATALOG = _ROOT / "verification/protected_security_tests.json"


def protected_behaviors(source: str) -> dict[str, list[int]]:
    """Read stable behavior ownership without importing application test modules."""

    def tests(nodes: list[ast.stmt]):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                yield node
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                yield from tests(node.body)

    behaviors: dict[str, list[int]] = defaultdict(list)
    for node in tests(ast.parse(source).body):
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or ast.unparse(decorator.func) != "pytest.mark.protected_behavior":
                continue
            if (
                len(decorator.args) != 1
                or decorator.keywords
                or not isinstance(decorator.args[0], ast.Constant)
                or not isinstance(decorator.args[0].value, str)
                or not decorator.args[0].value
            ):
                raise ValueError(f"line {decorator.lineno}: protected_behavior requires one stable string ID")
            behaviors[decorator.args[0].value].append(node.lineno)
    return behaviors


def main() -> int:
    parser = argparse.ArgumentParser(description="Retain security behaviors across test renames and moves.")
    parser.add_argument("--root", type=Path, default=_ROOT)
    args = parser.parse_args()
    required: dict[str, str] = json.loads(_CATALOG.read_text())
    owners: dict[str, list[str]] = defaultdict(list)
    for path in sorted((args.root / "tests").rglob("*.py")):
        for identifier, lines in protected_behaviors(path.read_text()).items():
            owners[identifier].extend(f"{path.relative_to(args.root)}:{line}" for line in lines)
    errors = []
    for identifier in sorted(required.keys() | owners.keys()):
        if identifier not in required:
            errors.append(f"{identifier}: AF005 register the protected security behavior")
        elif not owners[identifier]:
            errors.append(f"{identifier}: AF005 restore protected security behavior: {required[identifier]}")
        elif len(owners[identifier]) != 1:
            errors.append(
                f"{identifier}: AF005 duplicate protected behavior ownership: {', '.join(owners[identifier])}"
            )
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
