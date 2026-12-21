"""Identify budget charges estimated from a dispatch reservation after its receipt window."""

from alembic import op
import sqlalchemy as sa

revision = "0385_estimated_budget_expiry"
down_revision = "0392_stopped_question_markers"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    table = "funder_delivery_events"
    op.add_column(table, sa.Column("estimated_ceiling", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.drop_constraint("funder_delivery_events_check", table, type_="check")
    op.create_check_constraint(
        "funder_delivery_events_check",
        table,
        """
        (kind = 'settle' AND transition_phase IS NOT NULL AND transition_phase = 'settled'
            AND adjustment_key IS NULL AND NOT estimated_ceiling)
        OR (kind = 'release' AND transition_phase IS NOT NULL AND transition_phase = 'rejected'
            AND adjustment_key IS NULL AND budget_charge_usd = 0 AND NOT estimated_ceiling)
        OR (kind = 'correct' AND transition_phase IS NULL AND adjustment_key IS NOT NULL
            AND previous_digest IS NOT NULL AND NOT estimated_ceiling)
        OR (kind = 'expire' AND transition_phase IS NULL AND adjustment_key IS NULL
            AND previous_digest IS NULL AND (estimated_ceiling OR budget_charge_usd = 0))
        """,
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    # Older binaries read the absolute budget charge on expiry. Dropping the marker
    # would make an existing estimate indistinguishable from factual settlement.
    raise RuntimeError("Roll back the application while retaining immutable budget charge evidence")
