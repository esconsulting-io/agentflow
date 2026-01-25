"""Drop agent_type column from agents table.

The agent_type column is no longer needed as agent identification
is handled through is_system_agent, implementation_type, and name.

Revision ID: 031_drop_agent_type
Revises: 030_fix_tools_columns
Create Date: 2026-01-23
"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "031_drop_agent_type"
down_revision = "030_fix_tools_columns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Drop the index first
    op.drop_index("idx_agent_type", table_name="agents")
    
    # Drop the column
    op.drop_column("agents", "agent_type")


def downgrade() -> None:
    # Re-add the column
    op.add_column(
        "agents",
        sa.Column("agent_type", sa.String(50), nullable=False, server_default="generic"),
    )
    
    # Re-create the index
    op.create_index("idx_agent_type", "agents", ["agent_type"])
