"""Add per-conversation citation handles.

A populated handle map is durable evidence: dropping/recreating it severs
stored references. Downgrade is allowed only while the table is empty, under
an exclusive lock; otherwise a separately reviewed preservation migration is
required. Application rollback must retain the mappings.

Revision ID: 0318_conversation_citation_handles
Revises: 0317_client_request_cancellation
Create Date: 2026-11-04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0318_conversation_citation_handles"
down_revision = "0317_client_request_cancellation"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "conversation_citation_handles",
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("ordinal", sa.BigInteger(), nullable=False),
        sa.Column("citation_type", sa.String(length=16), nullable=False),
        sa.Column("source_identity", sa.Text(), nullable=False),
        sa.Column("source_identity_digest", sa.String(length=64), nullable=False),
        sa.Column("citation", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "ordinal BETWEEN 1 AND 999999999", name="check_conversation_citation_handles_ordinal_positive"
        ),
        sa.CheckConstraint(
            "citation_type IN ('kb', 'web')",
            name="check_conversation_citation_handles_citation_type",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(citation) = 'object'",
            name="check_conversation_citation_handles_citation_object",
        ),
        sa.CheckConstraint(
            "source_identity_digest ~ '^[0-9a-f]{64}$'",
            name="check_conversation_citation_handles_digest",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("conversation_id", "ordinal"),
        sa.UniqueConstraint(
            "conversation_id",
            "citation_type",
            "source_identity_digest",
            name="uq_conversation_citation_handles_source",
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text("LOCK TABLE conversation_citation_handles IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM conversation_citation_handles)")):
        raise RuntimeError(
            "Citation mappings are populated; retain them or use a separately reviewed preservation migration"
        )
    op.drop_table("conversation_citation_handles")
