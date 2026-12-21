"""Admit the server-owned ``experiment`` conversation origin for evaluations.

Revision ID: 0301_experiment_origin
Revises: 0300_agent_lab_candidate_response_contract
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0301_experiment_origin"
down_revision = "0300_agent_lab_candidate_response_contract"
branch_labels = None
depends_on = None
backward_compatible = False


_EXPERIMENT_ORIGIN_TYPE = "experiment"

_ORIGIN_TYPES_WITHOUT_EXPERIMENT = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "agent_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
)

_ORIGIN_TYPES_WITH_EXPERIMENT = (*_ORIGIN_TYPES_WITHOUT_EXPERIMENT, _EXPERIMENT_ORIGIN_TYPE)


def _replace_origin_type_constraint(origin_types: tuple[str, ...]) -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check", if_exists=True)
    origin_type = sa.column("origin_type")
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        sa.or_(origin_type.is_(None), origin_type.in_(origin_types)),
    )


def upgrade() -> None:
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITH_EXPERIMENT)


def downgrade() -> None:
    existing_count = (
        op.get_bind()
        .execute(
            sa.text("SELECT COUNT(*) FROM conversations WHERE origin_type = :origin_type"),
            {"origin_type": _EXPERIMENT_ORIGIN_TYPE},
        )
        .scalar_one()
    )
    if existing_count:
        raise RuntimeError(
            f"Cannot remove experiment origin while {existing_count} experiment conversation(s) exist. "
            "Clean up experiment conversations before downgrading."
        )
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITHOUT_EXPERIMENT)
