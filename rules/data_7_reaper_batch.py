"""DATA-7/reaper-batch: a retention delete in SQL text that is not a bounded ``LIMIT ... SKIP LOCKED`` batch."""

from __future__ import annotations

import ast
import re

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_DELETE = re.compile(r"\bDELETE\s+FROM\b", re.IGNORECASE)
# A time-based predicate: the statement removes rows because they are old, which is what a reaper does.
_CLOCK = re.compile(
    r"\bnow\(\)|\bstatement_timestamp\(\)|\bclock_timestamp\(\)|\bcurrent_timestamp\b|\binterval\b"
    r"|:(?:cutoff|older_than|retention\w*|expires\w*)\b",
    re.IGNORECASE,
)
_LIMIT = re.compile(r"\bLIMIT\b", re.IGNORECASE)
_SKIP_LOCKED = re.compile(r"\bSKIP\s+LOCKED\b", re.IGNORECASE)


def _sql_strings(file: SourceFile):
    for node in file.of(ast.Constant):
        if isinstance(node.value, str):
            yield node.lineno, node.value
    for node in file.of(ast.JoinedStr):
        parts = (v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values)
        yield node.lineno, "".join(parts)


def check(file: SourceFile):
    for line, text in _sql_strings(file):
        if not _DELETE.search(text) or not _CLOCK.search(text):
            continue
        missing = [
            label for pattern, label in ((_LIMIT, "LIMIT"), (_SKIP_LOCKED, "SKIP LOCKED")) if not pattern.search(text)
        ]
        if missing:
            yield line, f"retention DELETE without {' and '.join(missing)}"


RULE = Rule(
    id="DATA-7/reaper-batch",
    title="retention delete is not a bounded LIMIT ... SKIP LOCKED batch",
    detector=Visitor(check),
    scope=PRODUCTION,
    fix=(
        "Select at most `:limit` keys `FOR UPDATE SKIP LOCKED` in a CTE and delete those, then run the statement "
        "through `agentflow_core.database.batched_reaper.reap_in_batches` (one transaction per batch, a run limit, "
        "`backlog_may_remain`)."
    ),
    example="agentflow_core/workers/scheduled_job_handlers.py:162",
    rationale=(
        "A retention delete runs over a backlog that, after an outage or on first deploy, is the whole table. One "
        "unbounded statement holds row locks and builds WAL in proportion to it, and two replicas running the same "
        "reaper block each other instead of splitting the work."
    ),
)
