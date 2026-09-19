"""Add the server-owned eval-attempt conversation origin."""

from alembic import op
import sqlalchemy as sa

revision = "0240_eval_attempt_origin"
down_revision = "0239_remove_retired_detected_timezone"
branch_labels = None
depends_on = None


_ORIGIN_TYPES_WITH_EVAL_ATTEMPT = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    # Preserve the legacy headless origin admitted by migration 0214 while
    # tightening the constraint for the new experiment origin.
    "agent_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
    "eval_attempt",
)

_ORIGIN_TYPES_WITHOUT_EVAL_ATTEMPT = _ORIGIN_TYPES_WITH_EVAL_ATTEMPT[:-1]


def _replace_origin_type_constraint(origin_types: tuple[str, ...]) -> None:
    op.drop_constraint("check_conversation_origin_type", "conversations", type_="check", if_exists=True)
    op.create_check_constraint(
        "check_conversation_origin_type",
        "conversations",
        sa.column("origin_type").is_(None) | sa.column("origin_type").in_(origin_types),
    )


def upgrade() -> None:
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITH_EVAL_ATTEMPT)


def downgrade() -> None:
    existing_count = (
        op.get_bind()
        .execute(sa.text("SELECT COUNT(*) FROM conversations WHERE origin_type = 'eval_attempt'"))
        .scalar_one()
    )
    if existing_count:
        raise RuntimeError(
            f"Cannot remove eval_attempt origin while {existing_count} eval conversation(s) exist. "
            "Clean up eval conversations before downgrading."
        )
    _replace_origin_type_constraint(_ORIGIN_TYPES_WITHOUT_EVAL_ATTEMPT)
