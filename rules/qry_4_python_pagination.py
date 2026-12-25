"""QRY-4/python-pagination: endpoints that load a whole list and slice a page out in Python."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Scope, Visitor

RULE = Rule(
    id="QRY-4/python-pagination",
    title="pagination in Python",
    mode="block",
    detector=Visitor(_qry.python_pagination),
    scope=Scope(include=("agentflow_core/app/endpoints/**",), exclude=PRODUCTION.exclude),
    fix=("Push the page into SQL with a keyset cursor and `LIMIT`; load only the rows you return."),
    example="agentflow_core/agent_mcp/run_service.py:201",
    rationale=("Slicing after loading reads every row on every page."),
)
