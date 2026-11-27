from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_CATALOG = _ROOT / "verification/protected_security_tests.json"


def test_names(source: str) -> set[str]:
    def collect(nodes: list[ast.stmt], prefix: str = "") -> set[str]:
        names = set()
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                names.add(prefix + node.name)
            elif isinstance(node, ast.ClassDef):
                names.update(collect(node.body, prefix + node.name + "::"))
        return names

    return collect(ast.parse(source).body)


def main() -> int:
    parser = argparse.ArgumentParser(description="Keep identified security tests when replacing implementation tests.")
    parser.add_argument("--root", type=Path, default=_ROOT)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    catalog: dict[str, list[str]] = json.loads(_CATALOG.read_text())
    unknown = set(args.paths) - catalog.keys()
    if unknown:
        parser.error(f"Paths are not in the protected-test catalog: {', '.join(sorted(unknown))}")
    failures = 0
    for relative in sorted(args.paths or catalog):
        path = args.root / relative
        present = test_names(path.read_text()) if path.is_file() else set()
        for name in sorted(set(catalog[relative]) - present):
            failures += 1
            print(
                f"{relative}: AF005 restore protected security test {name}; "
                "adapt its body to the new API instead of deleting it"
            )
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
