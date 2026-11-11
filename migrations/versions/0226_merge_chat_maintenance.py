"""Join chat admission and the deployed maintenance budget history without data changes."""

revision = "0226_merge_chat_maintenance"
down_revision = ("0225_funder_ledger_cutover", "0223_maintenance_workload_budget")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
