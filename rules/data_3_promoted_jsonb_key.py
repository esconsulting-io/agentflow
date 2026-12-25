"""DATA-3/promoted-jsonb-key: SQL reads a JSONB key that 0476 promoted to a typed generated column.

``batch_jobs.metadata`` ``operation``/``idempotency_key``, ``tools.extra_metadata`` ``version`` and
``conversation_runs.extra_metadata`` ``agent_id``/``retained_stop`` are generated columns (CQ-034). Filters, joins,
uniqueness and optimistic locks read the column, so the planner uses the column indexes and the CHECKs apply.
Self-contained rule (not part of the shared rules engine internals).
"""

from __future__ import annotations

import ast
import re

from rules._ast import docstring_nodes
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

# metadata->>'operation', j.metadata -> 'idempotency_key', ... (not extra_metadata: `\b` needs a non-word before it)
_BATCH_KEY = re.compile(r"\bmetadata\s*->>?\s*'(?P<key>operation|idempotency_key)'")
_EXTRA_KEY = re.compile(r"\bextra_metadata\s*->>?\s*'(?P<key>agent_id|retained_stop|version)'")
# llm_usage_events.metadata carries its own unrelated 'operation' key.
_OTHER_OPERATION_TABLE = "llm_usage_events"

_ORM_KEYS = {
    "job_metadata": {"operation", "idempotency_key"},
    "metadata": {"operation", "idempotency_key"},  # batch_jobs table columns: `.c.metadata[...]`
    "extra_metadata": {"agent_id", "retained_stop", "version"},
}
_ORM_OWNERS = {"job_metadata": None, "metadata": "c", "extra_metadata": {"ConversationRun", "ToolModel"}}
_SQL_ACCESSORS = {"astext", "as_string", "as_integer"}


def _sql_hits(node: ast.expr, text: str):
    for pattern in (_BATCH_KEY, _EXTRA_KEY):
        for match in pattern.finditer(text):
            if pattern is _BATCH_KEY and _OTHER_OPERATION_TABLE in text and "batch_jobs" not in text:
                continue
            line = node.lineno + text.count("\n", 0, match.start())
            yield line, f"SQL reads promoted JSONB key {match.group()!s}"


def _orm_hit(node: ast.Attribute):
    """``BatchJob.job_metadata["operation"].astext`` and friends."""
    if node.attr not in _SQL_ACCESSORS or not isinstance(node.value, ast.Subscript):
        return None
    subscript = node.value
    key = subscript.slice
    column = subscript.value
    if not (isinstance(key, ast.Constant) and isinstance(column, ast.Attribute)):
        return None
    keys = _ORM_KEYS.get(column.attr)
    if keys is None or key.value not in keys:
        return None
    owner = _ORM_OWNERS[column.attr]
    owner_name = column.value.attr if isinstance(column.value, ast.Attribute) else getattr(column.value, "id", "")
    if owner == "c" and owner_name != "c":
        return None
    if isinstance(owner, set) and owner_name not in owner:
        return None
    return node.lineno, f"ORM reads promoted JSONB key {column.attr}[{key.value!r}]"


def check(file: SourceFile):
    docstrings = docstring_nodes(file.tree)
    found: set[tuple[int, str]] = set()
    in_fstring: set[int] = set()
    for joined in file.of(ast.JoinedStr):
        parts = [value for value in joined.values if isinstance(value, ast.Constant)]
        in_fstring.update(id(part) for part in parts)
        text = "".join(str(value.value) if isinstance(value, ast.Constant) else "{}" for value in joined.values)
        found.update(_sql_hits(joined, text))
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and id(node) not in docstrings and id(node) not in in_fstring:
            found.update(_sql_hits(node, node.value))
    for node in file.of(ast.Attribute):
        hit = _orm_hit(node)
        if hit:
            found.add(hit)
    yield from sorted(found)


RULE = Rule(
    id="DATA-3/promoted-jsonb-key",
    title="SQL reads a JSONB key promoted to a column",
    detector=Visitor(check),
    mode="block",
    # The ORM declares the generated columns' expressions; that is the one place the keys are read.
    scope=PRODUCTION.but(exclude=["agentflow_core/database/migration_models.py"]),
    fix=(
        "Read the generated column: batch_jobs.operation / batch_jobs.idempotency_key (BatchJob.operation), "
        "tools.revision, conversation_runs.agent_id and conversation_runs.retained_stop_* "
        "(job_id, tenant_id, authority, requested_by, scope_partition_key, has_scope_partition_key, started_at)."
    ),
    example="agentflow_core/batch/job_store.py",
    rationale=(
        "Filters, uniqueness and optimistic locks on JSONB keys bypass the typed columns' CHECKs and indexes "
        "(CQ-034). Migration 0476 made each key a generated column; reading the key again reintroduces the drift."
    ),
)
