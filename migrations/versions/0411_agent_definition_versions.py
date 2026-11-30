"""Retain superseded authored agent settings without restoring grants or instances."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0411_agent_definition_versions"
down_revision = "0410_prompt_block_definition_versions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("agents", sa.Column("revision", sa.Integer(), nullable=False, server_default="1"))
    # The constant default establishes all existing values; enforce future writes without scanning the table.
    op.create_check_constraint("ck_agents_revision", "agents", "revision > 0", postgresql_not_valid=True)
    op.create_table(
        "agent_definition_versions",
        sa.Column("agent_id", sa.String(255), sa.ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        sa.Column("superseded_by_user_id", sa.String(255)),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="ck_agent_definition_versions_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM agent_definition_versions)")):
        raise RuntimeError("A populated agent history must be retained before downgrade")
    op.drop_table("agent_definition_versions")
    op.drop_constraint("ck_agents_revision", "agents", type_="check")
    op.drop_column("agents", "revision")
