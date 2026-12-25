"""QRY-1/mixed-session-styles: modules that use a scope helper and still open raw sessions."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Visitor

RULE = Rule(
    id="QRY-1/mixed-session-styles",
    title="module mixes session styles",
    mode="block",
    detector=Visitor(_qry.mixed_session_styles),
    scope=PRODUCTION.but(
        # The session machinery opens raw sessions by design; db_session.py defines session_scope/write_scope and
        # connection.py defines tenant_session_scope/tenant_write_scope.
        exclude=[
            "agentflow_core/database/connection.py",
            "agentflow_core/database/tenant_registry.py",
            "agentflow_core/utils/db_session.py",
            "agentflow_core/database/bounded_transaction.py",
        ]
    ),
    fix=(
        "Finish the module: once it calls any of `session_scope`, `write_scope`, `tenant_session_scope` or "
        "`tenant_write_scope`, every data-access function takes `session` and opens through those helpers (reads "
        "through `session_scope`, writes through `write_scope`); raw opens stay only in boundary functions."
    ),
    example="agentflow_core/utils/db_session.py:1",
    rationale=("A half-converted module reads as converted while some of its functions still take their own checkout."),
)
