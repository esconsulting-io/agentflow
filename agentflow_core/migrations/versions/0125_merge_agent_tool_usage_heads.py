"""Merge the agent-tool assignment and typed usage migration heads.

Revision ID: 0125_merge_agent_tool_usage_heads
Revises: 0124_merge_agent_tool_and_principal_identity_heads, 0124_typed_usage_outbox
Create Date: 2026-07-11
"""

from __future__ import annotations

revision = "0125_merge_agent_tool_usage_heads"
down_revision = (
    "0124_merge_agent_tool_and_principal_identity_heads",
    "0124_typed_usage_outbox",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
