"""Join the shared runtime lineage with the verified automation delivery indexes."""

revision = "0390_automation_shared"
down_revision = ("0389_reasoning_artifact_parts", "0385_agent_message_shared")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
