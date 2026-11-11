"""Join recovery and maintenance without rewriting either deployed revision.

Alembic applies only the missing parent branch before recording this merge.
This revision performs no schema or accounting-data operations of its own.
"""

revision = "0221_merge_recovery_maintenance"
down_revision = ("0220_maintenance_progress", "0220_funder_recovery")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
