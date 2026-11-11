"""Generated tsvector columns + GIN indexes on memory_blocks and conversation_parts.

Mirrors the kb_documents FTS pattern from 0001_baseline_schema.py:349-360 so
archival recall (whole-block ranking) and conversation search (part-level
ranking) both run against ts_rank scores from a single SQL query instead of
in-Python token scoring or ILIKE.

``memory_blocks.content`` is non-null with a default of empty string, so the
generated column expression can call ``to_tsvector('english', content)``
directly. ``conversation_parts.content`` is nullable (tool/system parts can
omit transcript text) so the expression wraps it in ``coalesce(content, '')``
to keep the generated column total.
"""

from alembic import op
import sqlalchemy as sa

revision = "0064_memory_fts_columns"
down_revision = "0063_rename_streaming_status_column"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            ALTER TABLE memory_blocks
                ADD COLUMN content_tsvector TSVECTOR
                GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
            """
        )
    )
    op.execute(sa.text("CREATE INDEX idx_memory_blocks_fts ON memory_blocks USING GIN(content_tsvector)"))

    op.execute(
        sa.text(
            """
            ALTER TABLE conversation_parts
                ADD COLUMN content_tsvector TSVECTOR
                GENERATED ALWAYS AS (to_tsvector('english', coalesce(content, ''))) STORED
            """
        )
    )
    op.execute(sa.text("CREATE INDEX idx_conversation_parts_fts ON conversation_parts USING GIN(content_tsvector)"))


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_conversation_parts_fts"))
    op.execute(sa.text("ALTER TABLE conversation_parts DROP COLUMN IF EXISTS content_tsvector"))
    op.execute(sa.text("DROP INDEX IF EXISTS idx_memory_blocks_fts"))
    op.execute(sa.text("ALTER TABLE memory_blocks DROP COLUMN IF EXISTS content_tsvector"))
