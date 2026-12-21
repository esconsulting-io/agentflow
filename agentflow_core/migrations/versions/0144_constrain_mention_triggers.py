"""Constrain tenant mention triggers to the editor-owned catalog.

Revision ID: 0144_constrain_mention_triggers
Revises: 0143_drop_skill_required_any_tools
"""

from alembic import op
import sqlalchemy as sa

revision = "0144_constrain_mention_triggers"
down_revision = "0143_drop_skill_required_any_tools"
branch_labels = None
depends_on = None
backward_compatible = False

CONSTRAINT_NAME = "check_mention_types_trigger_allowed"
ALLOWED_TRIGGER_EXPRESSION = "trigger IN ('@', '#', '/')"


def upgrade() -> None:
    unsupported_triggers = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT DISTINCT trigger
                FROM mention_types
                WHERE trigger NOT IN ('@', '#', '/')
                ORDER BY trigger
                """
            )
        )
        .scalars()
        .all()
    )
    if unsupported_triggers:
        rendered = ", ".join(repr(trigger) for trigger in unsupported_triggers)
        raise RuntimeError(
            f"Cannot constrain mention_types.trigger; unsupported persisted mention triggers: {rendered}"
        )

    op.create_check_constraint(CONSTRAINT_NAME, "mention_types", ALLOWED_TRIGGER_EXPRESSION)


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT_NAME, "mention_types", type_="check")
