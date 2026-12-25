"""QRY-4/per-item-await: `await <x>Service.get_*(...)` once per item in a loop or comprehension."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Scope, Visitor

RULE = Rule(
    id="QRY-4/per-item-await",
    title="per-item service read in a loop",
    mode="block",
    detector=Visitor(_qry.per_item_awaits),
    scope=Scope(include=("agentflow_core/app/**", "agentflow_core/streaming/**"), exclude=PRODUCTION.exclude),
    fix=("Read all items with one bulk call on one session (`get_many(ids, session=...)`), then map the results."),
    example="agentflow_core/utils/db_session.py:1",
    rationale=("N awaits are N round trips and often N checkouts; asyncio.gather does not fix an N+1."),
)
