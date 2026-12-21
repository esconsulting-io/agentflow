"""ERR-4 keeps its list of DomainOperationError subclasses in step with the tree."""

from __future__ import annotations

import ast
from pathlib import Path

from rules._ast import call_name
from rules._err4 import DOMAIN_ERRORS

ROOT = Path(__file__).resolve().parents[3]


def _domain_error_subclasses() -> set[str]:
    unread = {
        path: path.read_text(encoding="utf-8")
        for directory in ("app", "framework", "agentflow_core", "agents", "tools", "connection_providers")
        for path in (ROOT / directory).rglob("*.py")
    }
    bases: dict[str, set[str]] = {}
    known: set[str] = set()
    found = {"DomainOperationError"}
    while found:
        known |= found
        # A subclass names its base, so only files that contain a name found last time can add another.
        for path in [path for path, source in unread.items() if any(name in source for name in found)]:
            for node in ast.walk(ast.parse(unread.pop(path), filename=str(path))):
                if isinstance(node, ast.ClassDef):
                    bases.setdefault(node.name, set()).update(call_name(base) for base in node.bases)
        found = {name for name, parents in bases.items() if parents & known} - known
    return known


def test_every_domain_error_subclass_is_listed() -> None:
    missing = _domain_error_subclasses() - DOMAIN_ERRORS
    assert not missing, f"add to DOMAIN_ERRORS in rules/_err4.py: {sorted(missing)}"
