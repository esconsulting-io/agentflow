"""Require ``conversations.origin_type``.

A conversation without an origin takes the ``origin_type`` recorded in its earliest run's ``extra_metadata`` when
that value is a conversation origin. Every other one takes ``user_chat``, the origin every reader resolves a missing
value to: root-agent switching, the interactive tool context, topic eligibility, and the origin exclusion filters
of conversation lists and search.

``backward_compatible = True``: the previous release sets ``origin_type`` on every conversation it creates (the
create request model and ``ConversationService.create_conversation`` both default it to ``user_chat`` and reject
``null``), and it reads a stored ``user_chat`` exactly as it read a missing value.

Revision ID: 0340_conversation_origin_type_required
Revises: 0339_helper_models_follow_waterfall
Create Date: 2026-11-12
"""

from alembic import op
import sqlalchemy as sa

revision = "0340_conversation_origin_type_required"
down_revision = "0339_helper_models_follow_waterfall"
branch_labels = None
depends_on = None
backward_compatible = True

_CONSTRAINT = "check_conversation_origin_type"
_ORIGIN_TYPES = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "agent_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "teams_thread",
    "agent_lab",
    "experiment",
)


def _replace_constraint(condition: sa.ColumnElement[bool]) -> None:
    op.drop_constraint(_CONSTRAINT, "conversations", type_="check")
    op.create_check_constraint(_CONSTRAINT, "conversations", condition)


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            """
            UPDATE conversations AS c
            SET origin_type = COALESCE(
                (
                    SELECT r.extra_metadata ->> 'origin_type'
                    FROM conversation_runs AS r
                    WHERE r.conversation_id = c.id
                      AND r.extra_metadata ->> 'origin_type' = ANY(:origin_types)
                    ORDER BY r.started_at, r.id
                    LIMIT 1
                ),
                'user_chat'
            )
            WHERE c.origin_type IS NULL
            """
        ),
        {"origin_types": list(_ORIGIN_TYPES)},
    )
    op.alter_column("conversations", "origin_type", existing_type=sa.String(64), nullable=False)
    _replace_constraint(sa.column("origin_type").in_(_ORIGIN_TYPES))


def downgrade() -> None:
    origin_type = sa.column("origin_type")
    _replace_constraint(sa.or_(origin_type.is_(None), origin_type.in_(_ORIGIN_TYPES)))
    op.alter_column("conversations", "origin_type", existing_type=sa.String(64), nullable=True)
