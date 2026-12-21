"""Agents carry an ``available`` workspace switch; MainAgent is always available."""

from alembic import op
import sqlalchemy as sa

revision = "0331_agent_available"
down_revision = "0330_mcp_server_available"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("agents", sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.create_check_constraint("ck_agents_main_agent_available", "agents", "available OR name <> 'MainAgent'")


def downgrade() -> None:
    op.drop_constraint("ck_agents_main_agent_available", "agents", type_="check")
    op.drop_column("agents", "available")
