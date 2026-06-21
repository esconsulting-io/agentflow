"""Add Agent Lab conversation origin types."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0104_agent_lab_origin_types"
down_revision = "0103_clear_mainagent_system_prompt_override"
branch_labels = None
depends_on = None


_ORIGIN_TYPES_WITH_AGENT_LAB = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
    "agent_lab_lane",
)

_ORIGIN_TYPES_WITHOUT_AGENT_LAB = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
)


def _replace_conversation_origin_constraint(
    origin_types: tuple[str, ...],
    *,
    require_no_agent_lab_conversations: bool = False,
) -> None:
    if require_no_agent_lab_conversations:
        _assert_no_agent_lab_conversations()
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check")
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        f"origin_type IS NULL OR origin_type IN {origin_types!r}",
    )


def upgrade() -> None:
    _replace_conversation_origin_constraint(_ORIGIN_TYPES_WITH_AGENT_LAB)


def _assert_no_agent_lab_conversations() -> None:
    """Block downgrade while any Agent Lab data remains.

    Orphaned parent/lane records are still data to export or delete explicitly,
    not records for the migration to repair or discard.
    """
    count = (
        op.get_bind()
        .execute(sa.text("SELECT COUNT(*) FROM conversations WHERE origin_type IN ('agent_lab', 'agent_lab_lane')"))
        .scalar_one()
    )
    if count:
        raise RuntimeError(
            f"Cannot downgrade 0104 while {count} Agent Lab conversation(s) exist. "
            "Export or delete those sessions before removing the agent_lab origin types."
        )


def downgrade() -> None:
    _replace_conversation_origin_constraint(
        _ORIGIN_TYPES_WITHOUT_AGENT_LAB,
        require_no_agent_lab_conversations=True,
    )
