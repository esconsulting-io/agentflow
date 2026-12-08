"""ERR-4 keeps its list of DomainOperationError subclasses in step with the tree."""

from __future__ import annotations

import ast
from pathlib import Path

from rules._ast import call_name
from rules._err4 import DOMAIN_ERRORS

ROOT = Path(__file__).resolve().parents[3]


def _domain_error_subclasses() -> set[str]:
    bases: dict[str, set[str]] = {}
    for directory in ("app", "framework", "agents", "tools", "connection_providers"):
        for path in (ROOT / directory).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.ClassDef):
                    bases.setdefault(node.name, set()).update(call_name(base) for base in node.bases)
    known = {"DomainOperationError"}
    changed = True
    while changed:
        changed = False
        for name, parents in bases.items():
            if name not in known and parents & known:
                known.add(name)
                changed = True
    return known


def test_every_domain_error_subclass_is_listed() -> None:
    missing = _domain_error_subclasses() - DOMAIN_ERRORS
    assert not missing, f"add to DOMAIN_ERRORS in rules/_err4.py: {sorted(missing)}"
