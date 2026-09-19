"""Retain the deployed agent-run revision for existing tenant databases.

This revision was applied by an earlier migration line that was later
replaced by the current budget migration chain. The origin constraint is now
owned by the current application contract, so replaying that old migration is
neither necessary nor safe. Keep the deployed ID as a no-op marker and join
it back into the live chain at the next migration.
"""

revision = "0214_agent_run_conversation_origin"
down_revision = "0214_budget_change_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
