"""Record an explicit, once-only expiry of an unresolved dispatch hold.

An ``expire`` event releases the Redis hold of an attempt whose charge is still
unknown after the configured window; the attempt itself stays ``unknown``. A
later provider outcome for that attempt is delivered as a correction of the
expiry, so its ``settle``/``release`` event names the expiry as predecessor.
"""

from alembic import op

revision = "0291_funder_hold_expiry"
down_revision = "0290_budget_funding_provider"
branch_labels = None
depends_on = None
backward_compatible = False

_OUTCOMES = """
    (kind = 'settle' AND transition_phase IS NOT NULL AND transition_phase = 'settled'
        AND adjustment_key IS NULL)
    OR (kind = 'release' AND transition_phase IS NOT NULL AND transition_phase = 'rejected'
        AND adjustment_key IS NULL AND budget_charge_usd = 0)
    OR (kind = 'correct' AND transition_phase IS NULL AND adjustment_key IS NOT NULL
        AND previous_digest IS NOT NULL)
    OR (kind = 'expire' AND transition_phase IS NULL AND adjustment_key IS NULL
        AND previous_digest IS NULL AND budget_charge_usd = 0)
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("funder_delivery_events_kind_check", "funder_delivery_events", type_="check")
    op.drop_constraint("funder_delivery_events_check", "funder_delivery_events", type_="check")
    # Both replacements only admit more rows than before, so existing rows need
    # no validation scan under ACCESS EXCLUSIVE.
    op.create_check_constraint(
        "funder_delivery_events_kind_check",
        "funder_delivery_events",
        "kind IN ('settle', 'release', 'correct', 'expire')",
        postgresql_not_valid=True,
    )
    op.create_check_constraint(
        "funder_delivery_events_check", "funder_delivery_events", _OUTCOMES, postgresql_not_valid=True
    )
    op.execute("""
        CREATE UNIQUE INDEX funder_delivery_expiry_once ON funder_delivery_events(attempt_id)
            WHERE kind = 'expire'
    """)
    op.execute("SET LOCAL lock_timeout = DEFAULT")


def downgrade() -> None:
    # Expiry rows are financial audit evidence and old writers satisfy the widened
    # checks, so both stay. Only the once-only index goes: old writers never
    # expire, and leaving it would make a re-upgrade fail on CREATE INDEX.
    op.execute("DROP INDEX funder_delivery_expiry_once")
