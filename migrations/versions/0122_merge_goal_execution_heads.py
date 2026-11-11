"""Merge goal event and execution metrics migration heads.

Revision ID: 0122_merge_goal_execution_heads
Revises: 0121_goal_details_updated_event, 0121_execution_metrics_latency_stage_query
Create Date: 2026-07-06
"""

from __future__ import annotations

revision = "0122_merge_goal_execution_heads"
down_revision = ("0121_goal_details_updated_event", "0121_execution_metrics_latency_stage_query")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
