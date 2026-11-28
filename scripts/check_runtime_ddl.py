from __future__ import annotations

import argparse
import ast
from pathlib import Path
import re

_ROOT = Path(__file__).resolve().parents[1]
_DDL = re.compile(
    r"\b(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:UNIQUE|UNLOGGED)\s+)?|ALTER\s+|DROP\s+|TRUNCATE\s+)"
    r"(?:TABLE|INDEX|SCHEMA|EXTENSION|TYPE|DOMAIN|COLLATION|SEQUENCE|TRIGGER|FUNCTION|PROCEDURE|VIEW|MATERIALIZED\s+VIEW)\b",
    re.IGNORECASE,
)


def violations(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    failures: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if id(node) in docstrings:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = _DDL.search(node.value)
            if match:
                failures.add((node.lineno, match.group()))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"create_all", "drop_all"}
        ):
            failures.add((node.lineno, node.func.attr))
    return sorted(failures)


def main() -> int:
    parser = argparse.ArgumentParser(description="Keep application schema definitions owned by migrations.")
    parser.add_argument("--root", type=Path, default=_ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    for name in ("framework", "app", "tools"):
        if not (root / name / "__init__.py").is_file():
            parser.error(f"{root} is not an AgentFlow source tree; missing {name}/__init__.py")
    files = [root / "main.py"]
    for init in sorted(root.glob("*/__init__.py")):
        if init.parent.name not in {"tests", "scripts", "migrations"}:
            files.extend(sorted(init.parent.rglob("*.py")))
    failed = False
    for path in files:
        if "__pycache__" in path.parts:
            continue
        for line, operation in violations(path):
            failed = True
            print(
                f"{path.relative_to(root)}:{line}: AF002 runtime {operation}. "
                "Move schema DDL to migrations/versions/ and use the migrated schema at runtime; "
                "build indexes on hot tables with Alembic autocommit and CONCURRENTLY."
            )
    if not failed:
        print("Runtime schema ownership passed.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
