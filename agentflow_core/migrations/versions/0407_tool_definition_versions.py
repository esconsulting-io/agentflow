"""Retain superseded custom tool definitions independently of current execution grants."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0407_tool_definition_versions"
down_revision = "0406_skill_definition_versions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "tool_definition_versions",
        sa.Column(
            "tool_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        sa.Column("superseded_by_user_id", sa.String(255)),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="ck_tool_definition_versions_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM tool_definition_versions)")):
        raise RuntimeError("A populated tool history must be retained before downgrade")
    op.drop_table("tool_definition_versions")
