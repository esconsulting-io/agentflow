"""Guardrail instances hold only their editable settings, and "customized" compares against stored defaults.

``agent_guardrails`` drops the columns it copied from the catalog (``guardrail_slug``, ``label``, ``description``,
``stage``, ``execution_mode``, ``evaluator_type``). Runtime and settings reads join ``guardrails`` by
``guardrail_id``, so a code change to a built-in's stage, mode or evaluator reaches every agent that holds it.
``allowed_models`` is dropped from both tables: model eligibility comes from the tenant model policy. The instance
violation-action check cannot name the instance stage any more; it keeps the value set, and the service validates
``replace`` against the catalog stage. The upgrade refuses to run while an active instance's copied slug, stage,
execution mode or evaluator differs from its catalog row, naming each such row, so no instance silently changes how
it runs.

On both tables ``cadence_count`` becomes ``check_every_n_messages`` and ``response_violation_action`` becomes
``on_violation``; ``guardrails.is_custom`` becomes ``customized``. ``guardrails`` gains
``default_check_every_n_messages`` and ``default_on_violation`` so ``customized`` compares every setting against a
stored default. An uncustomized row's current values are its defaults; a customized row was compared against 1 and
``correct``, so those are its defaults, and every row keeps its ``customized`` value.

``backward_compatible = False``: the previous release reads and writes the dropped and renamed columns.

Revision ID: 0358_guardrail_catalog_columns
Revises: 0357_finish_inflight_kb_creations
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0358_guardrail_catalog_columns"
down_revision = "0357_finish_inflight_kb_creations"
branch_labels = None
depends_on = None
backward_compatible = False

_INSTANCE_COPIED_COLUMNS = ("guardrail_slug", "label", "description", "stage", "execution_mode", "evaluator_type")
_RENAMED_COLUMNS = (("cadence_count", "check_every_n_messages"), ("response_violation_action", "on_violation"))
_TABLES = ("guardrails", "agent_guardrails")


def _rename_settings(*, upgrade: bool) -> None:
    for table in _TABLES:
        for old, new in _RENAMED_COLUMNS:
            source, target = (old, new) if upgrade else (new, old)
            op.alter_column(table, source, new_column_name=target)
            op.execute(f"ALTER TABLE {table} RENAME CONSTRAINT check_{table}_{source} TO check_{table}_{target}")
    source, target = ("is_custom", "customized") if upgrade else ("customized", "is_custom")
    op.alter_column("guardrails", source, new_column_name=target)


def _refuse_diverged_instances() -> None:
    """Stop when an active instance would change identity, stage, mode or evaluator by reading its catalog row."""
    diverged = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT instance.agent_id, instance.guardrail_slug, catalog.slug AS catalog_slug,
                       instance.stage, catalog.stage AS catalog_stage,
                       instance.execution_mode, catalog.execution_mode AS catalog_execution_mode,
                       instance.evaluator_type, catalog.evaluator_type AS catalog_evaluator_type
                FROM agent_guardrails AS instance
                JOIN guardrails AS catalog ON catalog.id = instance.guardrail_id
                WHERE instance.is_active
                  AND (instance.guardrail_slug, instance.stage, instance.execution_mode, instance.evaluator_type)
                      IS DISTINCT FROM
                      (catalog.slug, catalog.stage, catalog.execution_mode, catalog.evaluator_type)
                ORDER BY instance.agent_id, instance.guardrail_slug
                """
            )
        )
        .mappings()
        .all()
    )
    if diverged:
        rows = "; ".join(
            f"agent {row['agent_id']} guardrail {row['guardrail_slug']}: "
            f"slug {row['guardrail_slug']}->{row['catalog_slug']}, stage {row['stage']}->{row['catalog_stage']}, "
            f"mode {row['execution_mode']}->{row['catalog_execution_mode']}, "
            f"evaluator {row['evaluator_type']}->{row['catalog_evaluator_type']}"
            for row in diverged
        )
        raise RuntimeError(
            f"0358 would change how {len(diverged)} active agent guardrail instances run, because their copied "
            f"fields differ from their catalog rows; review and reassign them before migrating: {rows}"
        )


def upgrade() -> None:
    _refuse_diverged_instances()
    op.drop_constraint("check_agent_guardrails_response_violation_action", "agent_guardrails", type_="check")
    op.drop_constraint("check_agent_guardrails_stage", "agent_guardrails", type_="check")
    op.drop_constraint("check_agent_guardrails_execution_mode", "agent_guardrails", type_="check")
    op.drop_constraint("check_agent_guardrails_evaluator_type", "agent_guardrails", type_="check")
    op.drop_constraint("check_agent_guardrails_allowed_models_array", "agent_guardrails", type_="check")
    op.drop_constraint("check_guardrails_allowed_models_array", "guardrails", type_="check")
    for column in (*_INSTANCE_COPIED_COLUMNS, "allowed_models"):
        op.drop_column("agent_guardrails", column)
    op.drop_column("guardrails", "allowed_models")
    op.create_check_constraint(
        "check_agent_guardrails_response_violation_action",
        "agent_guardrails",
        "response_violation_action IN ('correct', 'replace')",
    )

    _rename_settings(upgrade=True)
    op.add_column(
        "guardrails",
        sa.Column("default_check_every_n_messages", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "guardrails", sa.Column("default_on_violation", sa.String(16), nullable=False, server_default="correct")
    )
    op.execute(
        """
        UPDATE guardrails
        SET default_check_every_n_messages = check_every_n_messages, default_on_violation = on_violation
        WHERE NOT customized
        """
    )
    op.create_check_constraint(
        "check_guardrails_default_check_every_n_messages",
        "guardrails",
        "default_check_every_n_messages BETWEEN 1 AND 10000",
    )
    op.create_check_constraint(
        "check_guardrails_default_on_violation",
        "guardrails",
        "default_on_violation = 'correct' OR (default_on_violation = 'replace' AND stage = 'response')",
    )


def downgrade() -> None:
    op.drop_constraint("check_guardrails_default_on_violation", "guardrails", type_="check")
    op.drop_constraint("check_guardrails_default_check_every_n_messages", "guardrails", type_="check")
    op.drop_column("guardrails", "default_on_violation")
    op.drop_column("guardrails", "default_check_every_n_messages")
    _rename_settings(upgrade=False)

    # The copied columns are restored from the catalog row each instance belongs to.
    op.drop_constraint("check_agent_guardrails_response_violation_action", "agent_guardrails", type_="check")
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column("allowed_models", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        )
    op.add_column("agent_guardrails", sa.Column("guardrail_slug", sa.String(64), nullable=True))
    op.add_column("agent_guardrails", sa.Column("label", sa.Text(), nullable=True))
    op.add_column("agent_guardrails", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("agent_guardrails", sa.Column("stage", sa.String(16), nullable=True))
    op.add_column("agent_guardrails", sa.Column("execution_mode", sa.String(16), nullable=True))
    op.add_column("agent_guardrails", sa.Column("evaluator_type", sa.String(16), nullable=True))
    op.execute(
        """
        UPDATE agent_guardrails AS instance
        SET guardrail_slug = catalog.slug, label = catalog.label, description = catalog.description,
            stage = catalog.stage, execution_mode = catalog.execution_mode, evaluator_type = catalog.evaluator_type
        FROM guardrails AS catalog
        WHERE catalog.id = instance.guardrail_id
        """
    )
    for column in _INSTANCE_COPIED_COLUMNS:
        op.alter_column("agent_guardrails", column, nullable=False)
    op.alter_column("agent_guardrails", "allowed_models", server_default=None)
    op.create_check_constraint(
        "check_guardrails_allowed_models_array", "guardrails", "jsonb_typeof(allowed_models) = 'array'"
    )
    op.create_check_constraint(
        "check_agent_guardrails_allowed_models_array", "agent_guardrails", "jsonb_typeof(allowed_models) = 'array'"
    )
    op.create_check_constraint("check_agent_guardrails_stage", "agent_guardrails", "stage IN ('prompt', 'response')")
    op.create_check_constraint(
        "check_agent_guardrails_execution_mode", "agent_guardrails", "execution_mode IN ('blocking', 'background')"
    )
    op.create_check_constraint(
        "check_agent_guardrails_evaluator_type", "agent_guardrails", "evaluator_type IN ('llm', 'deterministic')"
    )
    op.create_check_constraint(
        "check_agent_guardrails_response_violation_action",
        "agent_guardrails",
        "response_violation_action = 'correct' OR (response_violation_action = 'replace' AND stage = 'response')",
    )
