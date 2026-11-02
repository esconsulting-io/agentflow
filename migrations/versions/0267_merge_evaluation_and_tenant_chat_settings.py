"""Merge evaluation question turns with current tenant chat settings.

Both parent histories remain intact. This revision changes only the migration graph.
"""

revision = "0267_merge_evaluation_tenant_chat"
down_revision = ("0266_evaluation_question_turns", "0251_tenant_chat_settings")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
