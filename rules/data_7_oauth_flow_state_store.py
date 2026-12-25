"""DATA-7/oauth-flow-state-store: OAuth flow state lives in ``oauth_flow_states``, read and written by one module.

CQ-094 merged four per-integration flow-state tables, each with its own expiry sweep, into ``oauth_flow_states``.
This rule keeps it that way: no new ``*oauth*state*`` table, and no module other than
``agentflow_core/oauth/flow_states.py``
touches the table, its ORM class or its expiry. Self-contained rule (not part of the shared rules engine internals).
"""

from __future__ import annotations

import ast
import re

from rules._ast import docstring_nodes
from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_OWNER = "agentflow_core/oauth/flow_states.py"
_STATE_TABLE = re.compile(r"\boauth_flow_states\b|\b[a-z_]*oauth_states?\b")
_TABLE_NAME = re.compile(r"oauth.*state|state.*oauth")


def check(file: SourceFile):
    docstrings = docstring_nodes(file.tree)
    found: set[tuple[int, str]] = set()
    for node in file.of(ast.Assign):
        if (
            any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and _TABLE_NAME.search(node.value.value)
            and node.value.value != "oauth_flow_states"
        ):
            found.add((node.lineno, f"new OAuth state table {node.value.value!r}"))
    if file.path in (_OWNER, "agentflow_core/database/migration_models.py"):
        yield from sorted(found)
        return
    for node in file.of(ast.Constant):
        if isinstance(node.value, str) and id(node) not in docstrings:
            match = _STATE_TABLE.search(node.value)
            if match and re.search(r"\b(SELECT|UPDATE|DELETE|INSERT|FROM|JOIN)\b", node.value, re.IGNORECASE):
                found.add((node.lineno, f"SQL on {match.group()} outside {_OWNER}"))
    for node in file.of(ast.Name):
        if node.id == "OAuthFlowState":
            found.add((node.lineno, f"OAuthFlowState used outside {_OWNER}"))
    for node in file.of(ast.ImportFrom):
        if any(alias.name == "OAuthFlowState" for alias in node.names):
            found.add((node.lineno, f"OAuthFlowState imported outside {_OWNER}"))
    yield from sorted(found)


RULE = Rule(
    id="DATA-7/oauth-flow-state-store",
    title="OAuth flow state outside the one store",
    detector=Visitor(check),
    mode="block",
    scope=PRODUCTION,
    fix=(
        "Use agentflow_core/oauth/flow_states.py: new_flow_state() to start a flow, consume_flow_state() to use it, "
        "and the oauth_flow_state_reaper job for expiry. Add a flow_kind there rather than a new table."
    ),
    example="agentflow_core/slack/user_links.py",
    rationale=(
        "Four OAuth flow-state tables had four expiry conventions, clock types and delete-expired paths (CQ-094). "
        "One table, one consume helper and one sweeper keep single-use and expiry semantics identical everywhere."
    ),
)
