"""Rename the system tool in place so approvals, selections and opt-outs retain their IDs.

Artifact definitions have name-derived IDs. Move their grants to the new definition, leaving
prior result instances, type metadata and conversation markers readable by the Python reader.
Drain previous writers before upgrading. They cannot resolve the new skill requirements.
"""

from alembic import op
import sqlalchemy as sa

from agentflow_core.migrations.irreversible import IrreversibleMigration

revision = "0521_execute_code"
down_revision = "0520_eval_holdout"
branch_labels = None
depends_on = None
backward_compatible = False
incompatible_reason = (
    "Old writers cannot resolve renamed skill dependencies and would recreate the old tool, splitting "
    "approvals and opt-outs. Drain writers before the one-step cutover. Approved by Justin Swansburg."
)


def upgrade() -> None:
    # A tenant-owned name collision must fail the transaction, never transfer its permissions.
    op.execute(
        sa.text("""
        UPDATE tools SET name = 'execute_code', updated_at = CURRENT_TIMESTAMP,
            extra_metadata = extra_metadata || jsonb_build_object('version', revision + 1)
        WHERE name = 'python_analysis' AND source = 'system'
    """)
    )
    op.execute(
        sa.text("""
        INSERT INTO artifacts (id, name, label, description, icon, supports_streaming)
        SELECT '6016504e-95fc-5877-b75c-0261b328cd5f', 'code_execution_result', 'Code Result',
               'Output from execute_code', 'code_bracket', false
        FROM artifacts WHERE id = '572b52b8-7092-505a-a3d4-116f95ec8439'
        ON CONFLICT (id) DO NOTHING
    """)
    )
    op.execute(
        sa.text("""
        UPDATE agent_artifacts SET artifact_id = '6016504e-95fc-5877-b75c-0261b328cd5f'
        WHERE artifact_id = '572b52b8-7092-505a-a3d4-116f95ec8439'
          AND EXISTS (SELECT 1 FROM artifacts WHERE id = '6016504e-95fc-5877-b75c-0261b328cd5f')
    """)
    )
    op.execute(
        sa.text("""
        UPDATE artifacts SET available = false, updated_at = CURRENT_TIMESTAMP
        WHERE available AND id = '572b52b8-7092-505a-a3d4-116f95ec8439'
    """)
    )
    op.execute(
        sa.text("""
        UPDATE skills SET
          required_tools = CASE WHEN required_tools ? 'python_analysis'
            THEN (required_tools - 'python_analysis' - 'execute_code') || '["execute_code"]'::jsonb
            ELSE required_tools END,
          required_artifacts = CASE WHEN required_artifacts ? 'python_execution_result'
            THEN (required_artifacts - 'python_execution_result' - 'code_execution_result')
                 || '["code_execution_result"]'::jsonb
            ELSE required_artifacts END,
          revision = revision + 1, updated_at = CURRENT_TIMESTAMP
        WHERE required_tools ? 'python_analysis' OR required_artifacts ? 'python_execution_result'
    """)
    )


def downgrade() -> None:
    raise IrreversibleMigration("A previous runtime cannot represent JavaScript executions or subsequent tool choices.")
