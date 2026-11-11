"""Merge the stacked agent-tool and skill-requirement migration heads.

Revision ID: 0127_merge_agent_tool_and_skill_heads
Revises: 0125_merge_agent_tool_usage_heads, 0126_agent_tool_ids, 0126_skill_tool_requirements
Create Date: 2026-07-11
"""

from __future__ import annotations

revision = "0127_merge_agent_tool_and_skill_heads"
down_revision = (
    "0125_merge_agent_tool_usage_heads",
    "0126_agent_tool_ids",
    "0126_skill_tool_requirements",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
