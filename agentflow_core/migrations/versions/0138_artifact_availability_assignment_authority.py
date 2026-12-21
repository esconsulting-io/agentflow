"""Align artifact availability and assignment authority.

Revision ID: 0138_artifact_availability_assignment_authority
Revises: 0137_kb_creation_operations
Create Date: 2026-07-14
"""

from alembic import op
import sqlalchemy as sa

revision = "0138_artifact_availability_assignment_authority"
down_revision = "0137_kb_creation_operations"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_index("idx_artifacts_enabled_active", table_name="artifacts")
    op.alter_column("artifacts", "enabled", new_column_name="available", existing_type=sa.Boolean())
    op.create_index("idx_artifacts_available_active", "artifacts", ["available", "is_active"])

    # Existing assignment rows have no provenance. Classify them as user-owned
    # so convergence cannot overwrite a tenant's prior assignment choice.
    op.add_column(
        "agent_artifacts",
        sa.Column("assignment_source", sa.String(length=32), server_default="user", nullable=False),
    )
    op.create_check_constraint(
        "check_agent_artifacts_assignment_source",
        "agent_artifacts",
        "assignment_source IN ('system_default', 'user')",
    )


def downgrade() -> None:
    op.drop_constraint("check_agent_artifacts_assignment_source", "agent_artifacts", type_="check")
    op.drop_column("agent_artifacts", "assignment_source")

    op.drop_index("idx_artifacts_available_active", table_name="artifacts")
    op.alter_column("artifacts", "available", new_column_name="enabled", existing_type=sa.Boolean())
    op.create_index("idx_artifacts_enabled_active", "artifacts", ["enabled", "is_active"])
