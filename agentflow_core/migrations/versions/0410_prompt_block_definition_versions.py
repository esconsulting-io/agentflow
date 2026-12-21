"""Retain superseded stored prompt block definitions independently of current execution grants."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0410_prompt_block_definition_versions"
down_revision = "0409_conversation_recovery_changes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "prompt_block_definition_versions",
        sa.Column(
            "prompt_block_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prompt_blocks.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        sa.Column("superseded_by_user_id", sa.String(255)),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="ck_prompt_block_definition_versions_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM prompt_block_definition_versions)")):
        raise RuntimeError("A populated prompt block history must be retained before downgrade")
    op.drop_table("prompt_block_definition_versions")
