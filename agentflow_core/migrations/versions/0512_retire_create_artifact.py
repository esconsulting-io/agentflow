"""Remove the retired creation tool from saved skill requirements.

Revision ID: 0512_retire_create_artifact
Revises: 0511_retire_agentflow_designer

XML persistence already works on the previous release. Preserve authored skill
bodies and other requirements, including on archived skills.
"""

from alembic import op
import sqlalchemy as sa

from migrations.irreversible import IrreversibleMigration

revision = "0512_retire_create_artifact"
down_revision = "0511_retire_agentflow_designer"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        sa.text("""
        UPDATE skills
        SET required_tools = required_tools - 'create_artifact',
            revision = revision + 1, updated_at = CURRENT_TIMESTAMP
        WHERE required_tools ? 'create_artifact'
    """)
    )


def downgrade() -> None:
    raise IrreversibleMigration("Removed skill tool selections cannot be reconstructed after later edits.")
