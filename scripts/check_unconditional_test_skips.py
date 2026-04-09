#!/usr/bin/env python3
"""Fail when unconditional pytest skip markers drift outside the allowlist.

This covers both:
- decorator form: @pytest.mark.skip(...)
- module marker form: pytestmark = [..., pytest.mark.skip(...), ...]
"""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter
from pathlib import Path

SKIP_DECORATOR_PATTERN = re.compile(r"^\s*@pytest\.mark\.skip\(")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _normalized_source(source_text: str, node: ast.AST) -> str:
    source = ast.get_source_segment(source_text, node)
    if source is None:
        return "pytest.mark.skip"
    return " ".join(source.strip().split())


def _is_pytest_mark_skip(node: ast.AST) -> bool:
    target = node.func if isinstance(node, ast.Call) else node

    if not isinstance(target, ast.Attribute) or target.attr != "skip":
        return False
    if not isinstance(target.value, ast.Attribute) or target.value.attr != "mark":
        return False
    return isinstance(target.value.value, ast.Name) and target.value.value.id == "pytest"


def _iter_pytestmark_nodes(node: ast.AST):
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for item in node.elts:
            if isinstance(item, ast.Starred):
                yield from _iter_pytestmark_nodes(item.value)
            else:
                yield from _iter_pytestmark_nodes(item)
        return

    yield node


def _is_pytestmark_target(target: ast.AST) -> bool:
    return isinstance(target, ast.Name) and target.id == "pytestmark"


def _collect_unconditional_skips(repo_root: Path) -> tuple[list[str], list[str]]:
    tests_dir = repo_root / "tests"
    skip_entries: list[str] = []
    parse_errors: list[str] = []

    for path in sorted(tests_dir.rglob("*.py")):
        rel_path = path.relative_to(repo_root).as_posix()
        source_text = path.read_text(encoding="utf-8")

        try:
            tree = ast.parse(source_text)
        except SyntaxError as exc:
            parse_errors.append(f"{rel_path}:{exc.lineno}:{exc.msg}")
            # Best-effort fallback for decorator form; keep behavior close to
            # previous script while still reporting parse failures.
            for line in source_text.splitlines():
                if SKIP_DECORATOR_PATTERN.match(line):
                    skip_entries.append(f"{rel_path}:{line.strip()}")
            continue

        # Decorator form: @pytest.mark.skip(...)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for decorator in node.decorator_list:
                    if _is_pytest_mark_skip(decorator):
                        skip_entries.append(f"{rel_path}:{_normalized_source(source_text, decorator)}")

        # Module form: pytestmark = [..., pytest.mark.skip(...), ...]
        for stmt in tree.body:
            value: ast.AST | None = None
            if isinstance(stmt, ast.Assign) and any(_is_pytestmark_target(t) for t in stmt.targets):
                value = stmt.value
            if isinstance(stmt, ast.AnnAssign) and _is_pytestmark_target(stmt.target):
                value = stmt.value

            if value is None:
                continue

            for marker_node in _iter_pytestmark_nodes(value):
                if _is_pytest_mark_skip(marker_node):
                    skip_entries.append(f"{rel_path}:{_normalized_source(source_text, marker_node)}")

    return skip_entries, parse_errors


def _load_allowlist(repo_root: Path) -> list[str]:
    allowlist_path = repo_root / "tests" / "policies" / "unconditional_skip_allowlist.txt"
    if not allowlist_path.exists():
        print(f"ERROR: Missing allowlist file: {allowlist_path}", file=sys.stderr)
        sys.exit(2)

    allowlist: list[str] = []
    for raw_line in allowlist_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        allowlist.append(line)

    return allowlist


def main() -> int:
    repo_root = _repo_root()
    found, parse_errors = _collect_unconditional_skips(repo_root)
    allowlist = _load_allowlist(repo_root)

    found_counts = Counter(found)
    allowlist_counts = Counter(allowlist)
    unexpected_counts = found_counts - allowlist_counts
    stale_counts = allowlist_counts - found_counts

    unexpected = sorted(unexpected_counts.items())
    stale = sorted(stale_counts.items())

    if not unexpected and not stale:
        print(f"Skip policy check passed ({len(found)} allowlisted unconditional skips).")
        return 0

    print("Skip policy violation detected.")
    if parse_errors:
        print("\nFiles with parse errors (check may be incomplete):")
        for error in parse_errors:
            print(f"  - {error}")
    if unexpected:
        print("\nUnexpected unconditional skip decorators (add issue-linked fix or update allowlist intentionally):")
        for entry, count in unexpected:
            suffix = f" (x{count})" if count > 1 else ""
            print(f"  - {entry}{suffix}")
    if stale:
        print("\nStale allowlist entries (remove from allowlist):")
        for entry, count in stale:
            suffix = f" (x{count})" if count > 1 else ""
            print(f"  - {entry}{suffix}")

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
