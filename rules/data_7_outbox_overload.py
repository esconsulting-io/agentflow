"""DATA-7/outbox-overload: ``persistence_outbox`` state read back out of ``last_error``, or usage columns on the queue.

CQ-033 gave the outbox typed ``state``/``claim_token``/``claimed_at``/``operator_retried_at`` columns and moved the
``record_llm_usage`` projection to ``persistence_outbox_llm_usage``. ``last_error`` is diagnostic text only. This
rule flags, in code that touches ``persistence_outbox``:

- SQL that filters or branches on ``last_error`` (``LIKE``/``~`` anywhere, or a comparison after ``WHERE``);
- Python that parses it (``...last_error...startswith(...)``);
- a ``usage_*`` column declared on the ``PersistenceOutbox`` model.
"""

from __future__ import annotations

import ast
import re

from rules._ast import docstring_nodes
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_OUTBOX = "persistence_outbox"
_PATTERN_MATCH = re.compile(r"\blast_error\s*(?:NOT\s+)?(?:I?LIKE|~|SIMILAR\s+TO)", re.IGNORECASE)
_WHERE_COMPARE = re.compile(r"\bWHERE\b(?:(?!\bSET\b)[\s\S])*?\blast_error\s*(?:=|<>|!=|\bIN\b)", re.IGNORECASE)


def _sql_texts(file: SourceFile):
    skipped = docstring_nodes(file.tree)
    for joined in file.of(ast.JoinedStr):
        skipped.update(id(value) for value in joined.values)
        yield joined.lineno, "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in joined.values)
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and id(node) not in skipped:
            yield node.lineno, node.value


def _usage_columns_on_model(file: SourceFile):
    for cls in file.of(ast.ClassDef):
        if cls.name != "PersistenceOutbox":
            continue
        for statement in cls.body:
            target = statement.target if isinstance(statement, ast.AnnAssign) else None
            if isinstance(target, ast.Name) and target.id.startswith("usage_"):
                yield statement.lineno, f"usage column {target.id} on PersistenceOutbox: use PersistenceOutboxLlmUsage"


def check(file: SourceFile):
    found: set[tuple[int, str]] = set(_usage_columns_on_model(file))
    if _OUTBOX not in file.source:
        yield from sorted(found)
        return
    for line, text in _sql_texts(file):
        if "last_error" not in text:
            continue
        if _PATTERN_MATCH.search(text) or _WHERE_COMPARE.search(text):
            found.add((line, "SQL reads outbox state from last_error: use state/claim_token/operator_retried_at"))
    for call in file.of(ast.Call):
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr == "startswith" and "last_error" in ast.unparse(func.value):
            found.add((call.lineno, "parses last_error: read the typed outbox state instead"))
    yield from sorted(found)


RULE = Rule(
    id="DATA-7/outbox-overload",
    title="outbox state read from last_error, or usage columns on persistence_outbox",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Read and write persistence_outbox.state ('pending'|'claimed'|'retry_exhausted'|'terminal'), claim_token/"
        "claimed_at for the LLM-usage lease and operator_retried_at for an operator retry; keep last_error as the "
        "redacted diagnostic. Put handler-specific typed columns on persistence_outbox_llm_usage (or a sibling table)."
    ),
    example="agentflow_core/workers/outbox_recovery.py",
    rationale=(
        "One text column that is at once a diagnostic, a lease token and an operator flag cannot be constrained, "
        "and a LIKE over it is a protocol nobody can see in the schema (CQ-033)."
    ),
)
