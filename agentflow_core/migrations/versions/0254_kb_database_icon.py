"""Use the Database icon for existing generic knowledge-base metadata.

Revision ID: 0254_kb_database_icon
Revises: 0253_kb_empty_index_management
"""

from alembic import op
import sqlalchemy as sa

revision = "0254_kb_database_icon"
down_revision = "0253_kb_empty_index_management"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE knowledge_bases
            SET config = jsonb_set(config, '{icon}', '"database"'::jsonb)
            WHERE config->>'icon' IN ('book', 'circle_stack', 'knowledge_base', 'knowledge-base')
                OR (jsonb_typeof(config) = 'object' AND config->>'icon' IS NULL)
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE tools
            SET configuration = jsonb_set(configuration, '{icon}', '"database"'::jsonb)
            WHERE name IN ('retrieval', 'list_knowledge_bases')
                AND configuration->>'icon' IN ('book', 'circle_stack', 'knowledge_base', 'knowledge-base')
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE mention_types SET icon = 'database'
            WHERE key = 'knowledge_base'
                AND icon IN ('book', 'circle_stack', 'knowledge_base', 'knowledge-base')
            """
        )
    )


def downgrade() -> None:
    # The original generic key cannot be recovered without changing Database
    # icons that users selected themselves. This presentation change is retained.
    pass
