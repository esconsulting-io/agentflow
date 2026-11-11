"""Merge the agent sampling and lab-session repair migration heads.

Revision ID: 0201_merge_agent_top_p_and_lab_session_heads
Revises: 0200_remove_unsupported_agent_top_p, 0200_repair_agent_lab_session_data
"""

from __future__ import annotations

revision = "0201_merge_agent_top_p_and_lab_session_heads"
down_revision = (
    "0200_remove_unsupported_agent_top_p",
    "0200_repair_agent_lab_session_data",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
