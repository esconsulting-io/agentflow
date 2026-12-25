"""QRY-4/list-route-limit: GET routes that return a bare list with no limit or cursor."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Scope, Visitor

RULE = Rule(
    id="QRY-4/list-route-limit",
    title="list route without a limit",
    mode="block",
    detector=Visitor(_qry.list_routes),
    scope=Scope(include=("agentflow_core/app/**",), exclude=PRODUCTION.exclude),
    fix=(
        "Take a capped `limit` and a `cursor`, and return a page with the next cursor. Changing an existing route's "
        "response is a behaviour change: its own PR, labelled `behaviour-change`."
    ),
    example="agentflow_core/app/endpoints/conversations.py:1",
    rationale=(
        "An unbounded list grows with the tenant's history until the response, the query and the client all time out."
    ),
)
