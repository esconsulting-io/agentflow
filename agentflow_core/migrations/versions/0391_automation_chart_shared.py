"""Join the shared chart migration with the parallel automation delivery lineage."""

revision = "0391_automation_chart_shared"
down_revision = ("0390_merge_chart_types_into_chart", "0390_automation_shared")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
