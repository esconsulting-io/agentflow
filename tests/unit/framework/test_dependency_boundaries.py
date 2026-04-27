"""Regression tests for source dependency direction."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.core]

ROOT = Path(__file__).resolve().parents[3]
FORBIDDEN_APP_IMPORT_ROOTS = (ROOT / "framework", ROOT / "tools")


def _is_app_module(module: str) -> bool:
    return module == "app" or module.startswith("app.")


def _python_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*.py") if "__pycache__" not in path.parts]


def _app_import_violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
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
    for root in FORBIDDEN_APP_IMPORT_ROOTS:
        for path in _python_files(root):
            violations.extend(_app_import_violations(path))

    assert not violations, "framework/ and tools/ must not import app/:\n" + "\n".join(violations)
