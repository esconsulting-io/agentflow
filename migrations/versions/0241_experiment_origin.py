"""Rename the eval-attempt conversation origin to experiment."""

from alembic import op
import sqlalchemy as sa

revision = "0241_experiment_origin"
down_revision = "0240_eval_attempt_origin"
branch_labels = None
depends_on = None


_ORIGIN_TYPES_WITH_EXPERIMENT = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "agent_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
    "experiment",
)

_ORIGIN_TYPES_WITH_EVAL_ATTEMPT = (*_ORIGIN_TYPES_WITH_EXPERIMENT[:-1], "eval_attempt")


def _create_origin_type_constraint(origin_types: tuple[str, ...]) -> None:
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        sa.column("origin_type").is_(None) | sa.column("origin_type").in_(origin_types),
    )


def _replace_origin_type_constraint(origin_types: tuple[str, ...]) -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check", if_exists=True)
    _create_origin_type_constraint(origin_types)


def upgrade() -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check", if_exists=True)
    op.execute(sa.text("UPDATE conversations SET origin_type = 'experiment' WHERE origin_type = 'eval_attempt'"))
    _create_origin_type_constraint(_ORIGIN_TYPES_WITH_EXPERIMENT)


def downgrade() -> None:
    existing_count = (
        op.get_bind()
        .execute(sa.text("SELECT COUNT(*) FROM conversations WHERE origin_type = 'experiment'"))
        .scalar_one()
    )
    if existing_count:
        raise RuntimeError(
            f"Cannot remove experiment origin while {existing_count} experiment conversation(s) exist. "
            "Clean up experiment conversations before downgrading."
        )
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITH_EVAL_ATTEMPT)
