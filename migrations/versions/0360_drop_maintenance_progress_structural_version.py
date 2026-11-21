"""Drop ``conversation_maintenance_progress.structural_version``.

Maintenance claims fence on ``claim_token`` and the claimed sequence interval. The copied conversation
``structural_version`` was stored on every claim and never compared, so nothing reads it.

``backward_compatible = False``: the previous release inserts and returns this column when it claims.

Revision ID: 0360_drop_maintenance_progress_structural_version
Revises: 0359_memories_hard_delete
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0360_drop_maintenance_progress_structural_version"
down_revision = "0359_memories_hard_delete"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_column("conversation_maintenance_progress", "structural_version")


def downgrade() -> None:
    op.add_column(
        "conversation_maintenance_progress",
        sa.Column("structural_version", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.execute(
        """
        UPDATE conversation_maintenance_progress p
        SET structural_version = c.structural_version
        FROM conversations c
        WHERE c.id = p.conversation_id
        """
    )
    op.alter_column("conversation_maintenance_progress", "structural_version", server_default=None)
