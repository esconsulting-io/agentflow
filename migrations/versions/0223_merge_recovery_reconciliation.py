"""Retain the deployed recovery-reconciliation merge revision.

This revision was originally a no-op merge of the recovery and maintenance
reconciliation branches. The maintenance reconciliation revision was later
chained directly after the recovery merge, making the two-parent merge
redundant, but tenant databases had already recorded this revision ID.

Keep the deployed ID as a linear no-op successor so both previously migrated
and fresh databases resolve the same history without editing ``alembic_version``.
"""

revision = "0223_merge_recovery_reconciliation"
down_revision = "0222_maintenance_claim_reconciliation"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
