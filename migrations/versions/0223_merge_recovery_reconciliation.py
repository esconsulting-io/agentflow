"""Join recovery and maintenance reconciliation without rewriting deployed history.

Alembic applies only the missing parent branch. This merge performs no schema
or accounting-data operations of its own.
"""

revision = "0223_merge_recovery_reconciliation"
down_revision = ("0221_merge_recovery_maintenance", "0222_maintenance_claim_reconciliation")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
