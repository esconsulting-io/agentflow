"""Give ``kb_documents`` typed ``embedding_model`` and ``kb_cache_fingerprint`` columns (DATA-3).

A chunk's embedding model was recorded only inside a JSONB fingerprint hash, so no query could tell which model's
vectors a row holds. Both columns are nullable here; ``0489_kb_chunk_embedding_space_fill`` fills existing rows and
the writer sets them on every new row.
"""

from alembic import op
import sqlalchemy as sa

revision = "0488_kb_chunk_embedding_space"
down_revision = "0491_agent_guardrail_subagent_archived_at"
branch_labels = None
depends_on = None
# Nullable columns: the previous release's inserts leave them NULL and its reads ignore them.
backward_compatible = True


def upgrade() -> None:
    op.add_column("kb_documents", sa.Column("embedding_model", sa.Text(), nullable=True))
    op.add_column("kb_documents", sa.Column("kb_cache_fingerprint", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("kb_documents", "kb_cache_fingerprint")
    op.drop_column("kb_documents", "embedding_model")
