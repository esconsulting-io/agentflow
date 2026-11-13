"""Allow a failure-message action for background response guardrails."""

from alembic import op

revision = "0343_background_response_actions"
down_revision = "0342_reasoning_config_canonical"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    for table in ("guardrails", "agent_guardrails"):
        name = f"check_{table}_response_violation_action"
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(
            name,
            table,
            "response_violation_action = 'correct' OR (response_violation_action = 'replace' AND stage = 'response')",
        )


def downgrade() -> None:
    for table in ("guardrails", "agent_guardrails"):
        name = f"check_{table}_response_violation_action"
        op.execute(f"UPDATE {table} SET response_violation_action = 'correct' WHERE execution_mode = 'background'")
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(
            name,
            table,
            "response_violation_action = 'correct' OR "
            "(response_violation_action = 'replace' AND stage = 'response' AND execution_mode = 'blocking')",
        )
