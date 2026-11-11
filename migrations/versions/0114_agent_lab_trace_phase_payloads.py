"""Store Agent Lab trace phase payloads as compressed blobs.

Revision ID: 0114_agent_lab_trace_phase_payloads
Revises: 0113_migrate_chat_latest_to_gpt55
Create Date: 2026-07-02
"""

from alembic import op
import sqlalchemy as sa

revision = "0114_agent_lab_trace_phase_payloads"
down_revision = "0113_migrate_chat_latest_to_gpt55"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS agent_lab_trace_phase_blobs (
                hash        BYTEA PRIMARY KEY CHECK (octet_length(hash) = 32),
                content     BYTEA NOT NULL,
                byte_size   INTEGER NOT NULL CHECK (byte_size >= 0),
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS agent_lab_trace_phase_payloads (
                part_id       TEXT PRIMARY KEY REFERENCES conversation_parts(id) ON DELETE CASCADE,
                content_hash  BYTEA NOT NULL REFERENCES agent_lab_trace_phase_blobs(hash),
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS agent_lab_trace_phase_payloads_content_hash_idx "
            "ON agent_lab_trace_phase_payloads (content_hash);"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS agent_lab_trace_phase_payloads_content_hash_idx;"))
    op.execute(sa.text("DROP TABLE IF EXISTS agent_lab_trace_phase_payloads;"))
    op.execute(sa.text("DROP TABLE IF EXISTS agent_lab_trace_phase_blobs;"))
