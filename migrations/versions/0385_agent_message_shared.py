"""Join the shared decision-model lineage with the parallel agent-message indexes."""

revision = "0385_agent_message_shared"
down_revision = ("0384_drop_retired_tool_skill_requirements", "0383_agent_message_indexes")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
