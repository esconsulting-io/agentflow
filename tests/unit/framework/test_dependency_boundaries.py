"""Regression tests for source dependency direction."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.utils.source_index import repository_python_trees

pytestmark = [pytest.mark.unit, pytest.mark.core]

ROOT = Path(__file__).resolve().parents[3]
FORBIDDEN_APP_IMPORT_ROOTS = (ROOT / "framework", ROOT / "tools")


def _is_app_module(module: str) -> bool:
    return module == "app" or module.startswith("app.")


def _app_import_violations(path: Path, tree: ast.Module) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_app_module(alias.name):
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module and _is_app_module(node.module):
            violations.append(f"{path.relative_to(ROOT)}:{node.lineno} imports from {node.module}")
    return violations


def test_framework_and_tools_do_not_import_app_layer() -> None:
    violations: list[str] = []
    for path, tree in repository_python_trees(ROOT):
        if any(path.is_relative_to(source_root) for source_root in FORBIDDEN_APP_IMPORT_ROOTS):
            violations.extend(_app_import_violations(path, tree))

    assert not violations, "framework/ and tools/ must not import app/:\n" + "\n".join(violations)
