"""Merge guardrail repair and scheduled-wakeup removal heads.

Revision ID: 0168_merge_guardrail_and_scheduled_wakeup_heads
Revises: 0166_repair_guardrail_test_contamination, 0167_drop_scheduled_wakeups
"""

from __future__ import annotations

revision = "0168_merge_guardrail_and_scheduled_wakeup_heads"
down_revision = (
    "0166_repair_guardrail_test_contamination",
    "0167_drop_scheduled_wakeups",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
