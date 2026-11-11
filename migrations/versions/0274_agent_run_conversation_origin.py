"""Admit the ``agent_chat`` conversation origin type.

Revision ID: 0274_agent_run_conversation_origin
Revises: 0273_a2mdx_single_data_source
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

# Keep the revision identifier stable for existing dependency references.
revision = "0274_agent_run_conversation_origin"
down_revision = "0273_a2mdx_single_data_source"
branch_labels = None
depends_on = None
backward_compatible = False


_AGENT_CHAT_ORIGIN_TYPE = "agent_chat"

_ORIGIN_TYPES_WITH_AGENT_CHAT = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    _AGENT_CHAT_ORIGIN_TYPE,
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
)

_ORIGIN_TYPES_WITHOUT_AGENT_CHAT = tuple(
    origin_type for origin_type in _ORIGIN_TYPES_WITH_AGENT_CHAT if origin_type != _AGENT_CHAT_ORIGIN_TYPE
)


def _replace_origin_type_constraint(origin_types: tuple[str, ...]) -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check", if_exists=True)
    origin_type = sa.column("origin_type")
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        sa.or_(origin_type.is_(None), origin_type.in_(origin_types)),
    )


def upgrade() -> None:
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITH_AGENT_CHAT)


def downgrade() -> None:
    """Refuse to narrow the constraint while headless-run conversations exist.

    Those rows are an agent run's persisted transcript, not records this
    migration may rewrite to another origin or delete.
    """
    remaining = (
        op.get_bind()
        .execute(
            sa.text("SELECT COUNT(*) FROM conversations WHERE origin_type = :origin_type"),
            {"origin_type": _AGENT_CHAT_ORIGIN_TYPE},
        )
        .scalar_one()
    )
    if remaining:
        raise RuntimeError(
            f"Cannot downgrade 0214 while {remaining} agent_chat conversation(s) exist. "
            "Export or delete those runs before removing the agent_chat origin type."
        )
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITHOUT_AGENT_CHAT)
