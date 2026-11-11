"""Replace memory blocks with row-level memories.

Revision ID: 0088_memory_rows
Revises: 0087_merge_0086_heads
Create Date: 2026-06-07
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0088_memory_rows"
down_revision = "0087_merge_0086_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "memories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("owner_user_id", sa.String(length=255), nullable=False),
        sa.Column("scope", sa.String(length=50), nullable=False),
        sa.Column("agent_id", sa.String(length=255), nullable=True),
        sa.Column("kind", sa.String(length=50), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("scope IN ('user', 'agent')", name="ck_memories_scope"),
        sa.CheckConstraint("kind IN ('core', 'archival')", name="ck_memories_kind"),
        sa.CheckConstraint(
            "(scope = 'user' AND agent_id IS NULL) OR (scope = 'agent' AND agent_id IS NOT NULL)",
            name="ck_memories_agent_scope",
        ),
        sa.CheckConstraint("btrim(content) <> ''", name="ck_memories_content_nonempty"),
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE memories
                ADD COLUMN content_tsvector TSVECTOR
                GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
            """
        )
    )
    op.create_index("idx_memories_owner_scope_kind", "memories", ["owner_user_id", "scope", "kind"])
    op.create_index("idx_memories_owner_agent_kind", "memories", ["owner_user_id", "agent_id", "kind"])
    op.execute(sa.text("CREATE INDEX idx_memories_fts ON memories USING GIN(content_tsvector)"))

    op.execute(
        sa.text(
            """
            INSERT INTO memories (owner_user_id, scope, agent_id, kind, content, created_at, updated_at)
            SELECT
                cleaned.owner_user_id,
                cleaned.scope,
                cleaned.agent_id,
                cleaned.kind,
                cleaned.content,
                cleaned.created_at,
                cleaned.updated_at
            FROM (
                SELECT
                    mb.owner_user_id,
                    CASE WHEN mb.subject_type = 'agent' THEN 'agent' ELSE 'user' END AS scope,
                    CASE
                        WHEN mb.subject_type = 'agent' AND mb.subject_id LIKE mb.owner_user_id || ':%'
                        THEN substring(mb.subject_id from length(mb.owner_user_id) + 2)
                        WHEN mb.subject_type = 'agent'
                        THEN mb.subject_id
                        ELSE NULL
                    END AS agent_id,
                    mb.block_type AS kind,
                    btrim(mb.content) AS content,
                    mb.created_at,
                    mb.updated_at
                FROM memory_blocks mb
                WHERE mb.block_type IN ('core', 'archival')
                  AND mb.subject_type IN ('user', 'agent')
                  AND btrim(mb.content) <> ''
            ) cleaned
            WHERE btrim(cleaned.content) <> ''
            """
        )
    )

    op.drop_table("memory_blocks")


def downgrade() -> None:
    op.create_table(
        "memory_blocks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("subject_type", sa.String(length=50), nullable=False),
        sa.Column("subject_id", sa.String(length=255), nullable=False),
        sa.Column("block_type", sa.String(length=100), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("owner_user_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("subject_type IN ('user', 'agent')", name="ck_memory_blocks_subject_type"),
        sa.UniqueConstraint(
            "subject_type",
            "subject_id",
            "block_type",
            "owner_user_id",
            name="uq_memory_blocks_subject_block_owner",
        ),
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE memory_blocks
                ADD COLUMN content_tsvector TSVECTOR
                GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
            """
        )
    )
    op.create_index("idx_memory_blocks_owner_subject", "memory_blocks", ["owner_user_id", "subject_type"])
    op.execute(sa.text("CREATE INDEX idx_memory_blocks_fts ON memory_blocks USING GIN(content_tsvector)"))

    op.execute(
        sa.text(
            """
            INSERT INTO memory_blocks (
                owner_user_id,
                subject_type,
                subject_id,
                block_type,
                content,
                created_at,
                updated_at
            )
            SELECT
                owner_user_id,
                scope AS subject_type,
                CASE
                    WHEN scope = 'agent' THEN owner_user_id || ':' || agent_id
                    ELSE owner_user_id
                END AS subject_id,
                kind AS block_type,
                string_agg(content, E'\\n' ORDER BY created_at, id::text) AS content,
                min(created_at) AS created_at,
                max(updated_at) AS updated_at
            FROM memories
            WHERE deleted_at IS NULL
            GROUP BY owner_user_id, scope, agent_id, kind
            """
        )
    )

    op.drop_index("idx_memories_fts", table_name="memories")
    op.drop_index("idx_memories_owner_agent_kind", table_name="memories")
    op.drop_index("idx_memories_owner_scope_kind", table_name="memories")
    op.drop_table("memories")
