"""Remove the retired clock tool from saved skill requirements.

Revision ID: 0514_retire_current_time
Revises: 0513_agent_mcp_grant_login_issuer

The previous release already timestamps user turns. Preserve authored skill
bodies and other requirements, including on archived skills.
"""

from alembic import op
import sqlalchemy as sa

from migrations.irreversible import IrreversibleMigration

revision = "0514_retire_current_time"
down_revision = "0513_agent_mcp_grant_login_issuer"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        sa.text("""
        UPDATE skills
        SET required_tools = required_tools - 'get_current_time',
            revision = revision + 1, updated_at = CURRENT_TIMESTAMP
        WHERE required_tools ? 'get_current_time'
    """)
    )


def downgrade() -> None:
    raise IrreversibleMigration("Removed skill tool selections cannot be reconstructed after later edits.")
