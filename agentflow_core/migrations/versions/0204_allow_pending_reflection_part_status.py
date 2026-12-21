"""Allow durable reflection-pending conversation parts.

Revision ID: 0204_allow_pending_reflection_part_status
Revises: 0203_collapse_legacy_agent_lab_lane_origin
Create Date: 2026-08-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0204_allow_pending_reflection_part_status"
down_revision = "0203_collapse_legacy_agent_lab_lane_origin"
branch_labels = None
depends_on = None
backward_compatible = False


_STATUS_CHECK = (
    "status IS NULL OR status IN ("
    "'queued', 'running', 'streaming', 'pending_reflection', 'completed', "
    "'failed', 'cancelled', 'failed_partial', 'cancelled_partial')"
)


def upgrade() -> None:
    op.drop_constraint("check_part_status", "conversation_parts", type_="check")
    op.create_check_constraint("check_part_status", "conversation_parts", _STATUS_CHECK)


def downgrade() -> None:
    pending_count = (
        op.get_bind()
        .execute(sa.text("SELECT COUNT(*) FROM conversation_parts WHERE status = 'pending_reflection'"))
        .scalar_one()
    )
    if pending_count:
        raise RuntimeError(
            f"Cannot downgrade pending reflection status while {pending_count} conversation part(s) still use it"
        )
    op.drop_constraint("check_part_status", "conversation_parts", type_="check")
    op.create_check_constraint(
        "check_part_status",
        "conversation_parts",
        "status IS NULL OR status IN ("
        "'queued', 'running', 'streaming', 'completed', 'failed', 'cancelled', "
        "'failed_partial', 'cancelled_partial')",
    )
