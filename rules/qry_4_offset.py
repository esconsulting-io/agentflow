"""QRY-4/offset: OFFSET pagination, as `.offset(...)` or SQL text `OFFSET :x`."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Visitor

RULE = Rule(
    id="QRY-4/offset",
    title="OFFSET pagination",
    mode="block",
    detector=Visitor(_qry.offsets),
    waiver_cases={
        "deprecated-offset": (
            "the one-release compatibility path of a route that now pages by cursor: it runs only when an old client "
            "still sends `offset > 0` (or `page > 1`) without a cursor, and is removed after that release (ES-1039)"
        ),
    },
    scope=PRODUCTION,
    fix=(
        "Page by a keyset: filter on the last row's sort key (`WHERE (created_at, id) < (:after_ts, :after_id)`), "
        "order by the same key and `LIMIT :page_size`; return the last key as the next cursor."
    ),
    example="agentflow_core/agent_mcp/run_service.py:201",
    rationale=("OFFSET makes the database read and discard every earlier row, so page N costs O(N) and grows forever."),
)
