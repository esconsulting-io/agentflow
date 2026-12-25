"""QRY-1/session-open: async functions that open their own tenant session instead of taking the caller's."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Visitor

RULE = Rule(
    id="QRY-1/session-open",
    title="function opens its own session",
    mode="block",
    detector=Visitor(_qry.session_open),
    scope=PRODUCTION.but(
        # The session machinery opens raw sessions by design.
        exclude=[
            "agentflow_core/database/connection.py",
            "agentflow_core/database/tenant_registry.py",
            "agentflow_core/utils/db_session.py",
            "agentflow_core/database/bounded_transaction.py",
        ]
    ),
    fix=(
        "Take `session: AsyncSession | None = None` and open through `session_scope(db, session)` for reads or "
        "`write_scope(db, session)` for writes (`tenant_session_scope` / `tenant_write_scope` where the code uses "
        "`get_async_session`), so callers can pass the session they already hold. A joined write never commits: "
        "the caller owns the transaction. Only boundary code (endpoints, workers, the turn orchestrator) opens a "
        "session for others."
    ),
    example="agentflow_core/utils/db_session.py:1",
    rationale=(
        "A helper that opens its own session cannot join its caller's transaction: composing N of them costs N pool "
        "checkouts and N admission permits, and nesting them deadlocks tenant admission under load."
    ),
)
