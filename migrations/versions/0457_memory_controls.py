"""Preserve existing privacy choices when separating memory controls.

Revision ID: 0457_memory_controls
Revises: 0456_evaluation_repetitions
"""

from alembic import op

from migrations.irreversible import IrreversibleMigration

revision = "0457_memory_controls"
down_revision = "0456_evaluation_repetitions"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Only explicit opt-outs need materializing; otherwise the new controls use their defaults.
    for table, column in (("user_settings", "settings"), ("tenant_config", "chat_settings")):
        op.execute(f"""
            UPDATE {table}
            SET {column} = jsonb_set(
                {column}, '{{capabilities}}',
                '{{"memoryLearningEnabled": false, "chatSearchEnabled": false}}'::jsonb
                    || ({column}->'capabilities')
            )
            WHERE {column} #> '{{capabilities,memoryEnabled}}' = 'false'::jsonb
        """)


def downgrade() -> None:
    raise IrreversibleMigration("Removing independent memory controls would discard user privacy choices.")
