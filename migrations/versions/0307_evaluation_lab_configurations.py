"""Evaluation scenario metadata, Lab configurations, tool mocks and agent configuration snapshots.

Revision ID: 0307_evaluation_lab_configurations
Revises: 0306_evaluation_judges

Consolidates the evaluation stack's step migrations (0268, 0269, 0270, 0272 on the
#1843 branch) into one revision on the integration chain; each step body is kept verbatim below.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0307_evaluation_lab_configurations"
down_revision = "0306_evaluation_judges"
branch_labels = None
depends_on = None
backward_compatible = False


# --- step: 0268_evaluation_scenario_metadata ---


def _upgrade_evaluation_scenario_metadata() -> None:
    op.add_column("evaluation_question_set_items", sa.Column("scenario_id", sa.String(255), nullable=True))
    op.add_column("evaluation_question_set_items", sa.Column("eval_environment", sa.String(255), nullable=True))
    op.add_column("evaluation_questions", sa.Column("scenario_id", sa.String(255), nullable=True))


def _downgrade_evaluation_scenario_metadata() -> None:
    op.drop_column("evaluation_questions", "scenario_id")
    op.drop_column("evaluation_question_set_items", "eval_environment")
    op.drop_column("evaluation_question_set_items", "scenario_id")


# --- step: 0269_evaluation_lab_configurations ---


def _upgrade_evaluation_lab_configurations() -> None:
    op.add_column("evaluation_runs", sa.Column("source_evaluation", postgresql.JSONB(), nullable=True))
    op.add_column("evaluation_runs", sa.Column("judge_request_overrides", postgresql.JSONB(), nullable=True))
    op.add_column("evaluation_candidate_attempts", sa.Column("request_overrides", postgresql.JSONB(), nullable=True))
    op.add_column("evaluation_candidate_attempts", sa.Column("label", sa.String(255), nullable=True))
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_model_reasoning_number", "evaluation_candidate_attempts", type_="unique"
    )
    op.create_index(
        "idx_evaluation_runs_lab_session",
        "evaluation_runs",
        [sa.text("(source_evaluation ->> 'session_id')")],
        postgresql_where=sa.text("source_evaluation IS NOT NULL"),
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_position_number",
        "evaluation_candidate_attempts",
        ["question_id", "candidate_position", "attempt_number"],
    )


def _downgrade_evaluation_lab_configurations() -> None:
    # Returning to the old schema would discard durable configuration/lineage.
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM evaluation_runs "
                "WHERE source_evaluation IS NOT NULL OR judge_request_overrides IS NOT NULL) "
                "OR EXISTS (SELECT 1 FROM evaluation_candidate_attempts "
                "WHERE request_overrides IS NOT NULL OR label IS NOT NULL)"
            )
        )
        .scalar_one()
    ):
        raise RuntimeError("Lab evaluation records must be preserved; downgrade is unavailable")
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_position_number", "evaluation_candidate_attempts", type_="unique"
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_model_reasoning_number",
        "evaluation_candidate_attempts",
        ["question_id", "model_id", "reasoning", "attempt_number"],
    )
    op.drop_column("evaluation_candidate_attempts", "label")
    op.drop_column("evaluation_candidate_attempts", "request_overrides")
    op.drop_index("idx_evaluation_runs_lab_session", table_name="evaluation_runs")
    op.drop_column("evaluation_runs", "source_evaluation")
    op.drop_column("evaluation_runs", "judge_request_overrides")


# --- step: 0270_evaluation_tool_mocks ---


def _upgrade_evaluation_tool_mocks() -> None:
    for table in ("evaluation_question_set_items", "evaluation_questions"):
        op.add_column(
            table, sa.Column("tool_mocks", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"))
        )


def _downgrade_evaluation_tool_mocks() -> None:
    for table in ("evaluation_question_set_items", "evaluation_questions"):
        if (
            op.get_bind()
            .execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE tool_mocks <> '[]'::jsonb)"))
            .scalar_one()
        ):
            raise RuntimeError("Saved tool mocks must be preserved; downgrade is unavailable")
    for table in ("evaluation_questions", "evaluation_question_set_items"):
        op.drop_column(table, "tool_mocks")


# --- step: 0272_evaluation_agent_configuration ---


def _upgrade_evaluation_agent_configuration() -> None:
    op.add_column("evaluation_runs", sa.Column("agent_configuration", postgresql.JSONB(), nullable=True))


def _downgrade_evaluation_agent_configuration() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS (SELECT 1 FROM evaluation_runs WHERE agent_configuration IS NOT NULL)"))
        .scalar_one()
    ):
        raise RuntimeError("Saved evaluation agent configurations must be preserved; downgrade is unavailable")
    op.drop_column("evaluation_runs", "agent_configuration")


def upgrade() -> None:
    _upgrade_evaluation_scenario_metadata()
    _upgrade_evaluation_lab_configurations()
    _upgrade_evaluation_tool_mocks()
    _upgrade_evaluation_agent_configuration()


def downgrade() -> None:
    _downgrade_evaluation_agent_configuration()
    _downgrade_evaluation_tool_mocks()
    _downgrade_evaluation_lab_configurations()
    _downgrade_evaluation_scenario_metadata()
