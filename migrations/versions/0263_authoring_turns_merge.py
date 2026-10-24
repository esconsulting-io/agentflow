"""Join resource-authoring restoration with the global agent turn default.

This revision changes only the graph; Alembic applies or reverses schema and
data operations through the parent revisions.
"""

revision = "0263_authoring_turns_merge"
down_revision = ("0262_restore_main_authoring", "0262_agent_default_turns_25")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
