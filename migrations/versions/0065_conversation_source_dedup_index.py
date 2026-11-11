"""Partial unique index on (user_id, source, source_id) for conversation dedup.

Server-generated opaque conversation_ids (``conv_<uuid12>``) replace the
client-constructed deterministic ids (e.g. ``dayatglance_<user>_<day>``) that
leaked the OAuth user id into primary keys and logs. Source-based dedup now
lives in this partial unique index instead of PK collision in
``create_conversation``.

The index is partial (``source_id IS NOT NULL``) so conversations without a
source key — e.g. ad-hoc playground threads — don't share a uniqueness
constraint they can never satisfy. Existing day-at-a-glance rows used the
client-id pattern and would map onto the new dedup key in inconsistent ways,
so the upgrade deletes them (user-approved; AgentFlow isn't in prod).
"""

from alembic import op
import sqlalchemy as sa

revision = "0065_conversation_source_dedup_index"
down_revision = "0064_memory_fts_columns"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM conversation_parts "
            "WHERE conversation_id IN (SELECT id FROM conversations WHERE source = 'day-at-a-glance')"
        )
    )
    op.execute(sa.text("DELETE FROM conversations WHERE source = 'day-at-a-glance'"))

    op.create_index(
        "ix_conversations_user_source_source_id",
        "conversations",
        ["user_id", "source", "source_id"],
        unique=True,
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_conversations_user_source_source_id", table_name="conversations")
