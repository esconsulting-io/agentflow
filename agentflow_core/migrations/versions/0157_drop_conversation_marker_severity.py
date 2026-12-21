"""Drop redundant conversation marker severity.

Revision ID: 0157_drop_conversation_marker_severity
Revises: 0156_default_approvals_never_expire
Create Date: 2026-07-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0157_drop_conversation_marker_severity"
down_revision = "0156_default_approvals_never_expire"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_constraint("check_conversation_marker_severity", "conversation_markers", type_="check")
    op.drop_column("conversation_markers", "severity")


def downgrade() -> None:
    op.add_column("conversation_markers", sa.Column("severity", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        "check_conversation_marker_severity",
        "conversation_markers",
        "severity IS NULL OR severity IN ('info', 'warning', 'error')",
    )
