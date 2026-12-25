"""DATA-7/raw-skip-locked: a ``SKIP LOCKED`` claim that does not go through ``agentflow_core.database.queue_claim``.

``skip_locked_claim(sql)`` and ``skip_locked_select(stmt)`` check every claim once: ordered, bounded, and naming the
relation it locks when it joins (CQ-033). A claim spelled by hand skips those checks, so it is flagged wherever it is
not an argument of ``skip_locked_claim(...)``.
"""

from __future__ import annotations

import ast
import re

from rules._ast import call_name, docstring_nodes
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_SKIP_LOCKED = re.compile(r"\bSKIP\s+LOCKED\b", re.IGNORECASE)
_HELPER = "skip_locked_claim"


def _inside_helper(file: SourceFile) -> set[int]:
    """Ids of every node passed (directly or nested) to ``skip_locked_claim(...)``."""
    inside: set[int] = set()
    for call in file.of(ast.Call):
        if call_name(call.func) == _HELPER:
            for arg in (*call.args, *(keyword.value for keyword in call.keywords)):
                inside.update(id(node) for node in ast.walk(arg))
    return inside


def check(file: SourceFile):
    inside = _inside_helper(file)
    skipped = docstring_nodes(file.tree) | inside
    found: set[tuple[int, str]] = set()
    for joined in file.of(ast.JoinedStr):
        if id(joined) in skipped:
            skipped.update(id(value) for value in joined.values)
            continue
        text = "".join(str(value.value) if isinstance(value, ast.Constant) else "{}" for value in joined.values)
        skipped.update(id(value) for value in joined.values)
        if _SKIP_LOCKED.search(text):
            found.add((joined.lineno, "FOR UPDATE SKIP LOCKED outside skip_locked_claim()"))
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and id(node) not in skipped and _SKIP_LOCKED.search(node.value):
            found.add((node.lineno, "FOR UPDATE SKIP LOCKED outside skip_locked_claim()"))
    for call in file.of(ast.Call):
        for keyword in call.keywords:
            if keyword.arg == "skip_locked" and not (
                isinstance(keyword.value, ast.Constant) and keyword.value.value is False
            ):
                found.add((call.lineno, "with_for_update(skip_locked=...) outside skip_locked_select()"))
    yield from sorted(found)


RULE = Rule(
    id="DATA-7/raw-skip-locked",
    title="SKIP LOCKED claim outside the queue_claim helpers",
    detector=Visitor(check),
    mode="block",
    # The helper module is where the clause is checked and applied.
    scope=PRODUCTION.but(exclude=["agentflow_core/database/queue_claim.py"]),
    fix=(
        "Wrap the SQL in `skip_locked_claim(...)` (`by_key=True` for a claim of one row by its key), or lock a "
        "SQLAlchemy select with `skip_locked_select(stmt, of=Model)`; both live in "
        "agentflow_core/database/queue_claim.py."
    ),
    example="agentflow_core/outbox_service.py",
    rationale=(
        "A hand-written SKIP LOCKED claim without ORDER BY starves old rows, one without LIMIT locks a whole backlog "
        "in one transaction, and one over a join without OF locks rows it does not own (CQ-033)."
    ),
)
