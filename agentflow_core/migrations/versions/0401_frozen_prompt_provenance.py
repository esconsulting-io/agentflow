"""Bind frozen prompt receipts to exact root executions without duplicating content."""

from alembic import op

revision = "0401_frozen_prompt_provenance"
down_revision = "0400_batch_queue_priority"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("ALTER TABLE conversation_system_prompts ADD COLUMN provenance jsonb")
    op.execute("""
        CREATE TABLE conversation_system_prompt_uses (
            conversation_id varchar(255) NOT NULL,
            call_id varchar(255) NOT NULL,
            message_id varchar(255) NOT NULL,
            scope_key varchar(64) NOT NULL,
            agent_id varchar(255) NOT NULL,
            user_id varchar(255) NOT NULL,
            PRIMARY KEY (conversation_id, call_id),
            FOREIGN KEY (conversation_id, scope_key)
                REFERENCES conversation_system_prompts(conversation_id, scope_key) ON DELETE CASCADE
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE conversation_system_prompt_uses")
    op.execute("ALTER TABLE conversation_system_prompts DROP COLUMN provenance")
