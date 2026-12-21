"""Drop the jsonb_ops GIN indexes no runtime predicate uses: ``kb_documents.chunk_metadata`` and ``skills.tags``.

Every runtime read of ``chunk_metadata`` projects keys with ``->``/``->>`` or tests presence with ``?`` beside a
``kb_id`` predicate (metadata filters, file access, document listing, fingerprints); none is a containment query the
planner would answer from this index, while every chunk insert of a KB build pays for indexing each key and value of
the document, including the chunk's contextual-retrieval text. ``skills.tags`` is only read whole and filtered in
Python, never with a JSONB operator.
"""

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0486_drop_kb_chunk_metadata_gin"
down_revision = "0485_agent_tool_archived_at"
branch_labels = None
depends_on = None
# No code names the index, so the previous release runs unchanged without it.
backward_compatible = True


def upgrade() -> None:
    drop_index_concurrently("idx_kb_documents_meta")
    drop_index_concurrently("idx_skills_tags")


def downgrade() -> None:
    create_index_concurrently("idx_skills_tags", "CREATE INDEX CONCURRENTLY idx_skills_tags ON skills USING GIN (tags)")
    create_index_concurrently(
        "idx_kb_documents_meta",
        "CREATE INDEX CONCURRENTLY idx_kb_documents_meta ON kb_documents USING GIN (chunk_metadata)",
    )
