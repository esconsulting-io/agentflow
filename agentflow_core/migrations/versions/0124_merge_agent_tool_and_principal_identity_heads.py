"""Merge agent-tool assignment and principal-identity migration heads.

Revision ID: 0124_merge_agent_tool_and_principal_identity_heads
Revises: 0123_agent_tool_assignment_authority, 0123_scheduled_wakeup_principal_identity
Create Date: 2026-07-11
"""

from __future__ import annotations

revision = "0124_merge_agent_tool_and_principal_identity_heads"
down_revision = (
    "0123_agent_tool_assignment_authority",
    "0123_scheduled_wakeup_principal_identity",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
