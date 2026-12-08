"""QRY-3/db-timeout-literal: Postgres timeouts set by hand outside the module that owns them."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Visitor

RULE = Rule(
    id="QRY-3/db-timeout-literal",
    title="hand-set database timeout",
    mode="ratchet",
    detector=Visitor(_qry.db_timeout_literals),
    scope=PRODUCTION.but(
        # The timeout profiles and the engine defaults own these settings.
        exclude=[
            "framework/database/bounded_transaction.py",
            "config/settings.py",
            "config/tenant_database.py",
        ]
    ),
    fix=(
        "Use `bounded_transaction(session, TimeoutProfile.X)` (framework/database/bounded_transaction.py); add a "
        "profile there if none fits."
    ),
    example="framework/budget/funder_delivery.py:34",
    rationale=("Hand-set timeouts drift: each site picks its own numbers, and some forget lock_timeout entirely."),
)
