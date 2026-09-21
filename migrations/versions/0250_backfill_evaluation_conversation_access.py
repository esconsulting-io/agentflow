"""Restore reviewer access to existing evaluation conversations."""

from alembic import op
import sqlalchemy as sa

revision = "0250_backfill_evaluation_conversation_access"
down_revision = "0249_evaluation_question_eval_environment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_eval_' || md5(source.conversation_id || ':' || source.owner_user_id),
                source.conversation_id,
                'user',
                source.owner_user_id,
                'viewer',
                'conversation_access_share',
                source.owner_user_id,
                source.created_at,
                source.updated_at
            FROM (
                SELECT DISTINCT
                    c.id AS conversation_id,
                    r.owner_user_id,
                    c.created_at,
                    c.updated_at
                FROM conversations c
                JOIN evaluation_candidate_attempts ca ON ca.conversation_id = c.id
                JOIN evaluation_questions q ON q.id = ca.question_id
                JOIN evaluation_runs r ON r.id = q.run_id
                WHERE c.origin_type = 'experiment'
                  AND r.owner_user_id IS NOT NULL
            ) source
            ON CONFLICT DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DELETE FROM conversation_grants
            WHERE id LIKE 'cg_eval_%'
            """
        )
    )
