"""drop artifact message foreign keys

Revision ID: 039_drop_artifact_message_foreign_keys
Revises: 8f16f18398e7
Create Date: 2026-02-07 16:53:59.827058

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '039_drop_artifact_message_foreign_keys'
down_revision = '8f16f18398e7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The artifact middleware creates artifacts mid-stream, before the assistant
    # message row is persisted. The FK constraints on created_by_message_id and
    # updated_by_message_id cause IntegrityError because the referenced message
    # doesn't exist yet. These columns are soft informational references; strict
    # referential integrity is not required.
    op.drop_constraint(
        "artifacts_created_by_message_id_fkey", "artifacts", type_="foreignkey"
    )
    op.drop_constraint(
        "artifacts_updated_by_message_id_fkey", "artifacts", type_="foreignkey"
    )


def downgrade() -> None:
    op.create_foreign_key(
        "artifacts_created_by_message_id_fkey",
        "artifacts",
        "messages",
        ["created_by_message_id"],
        ["message_id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "artifacts_updated_by_message_id_fkey",
        "artifacts",
        "messages",
        ["updated_by_message_id"],
        ["message_id"],
        ondelete="SET NULL",
    )