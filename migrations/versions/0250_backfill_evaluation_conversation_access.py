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
            DELETE FROM conversation_grants grant_row
            USING conversations conversation
            JOIN evaluation_candidate_attempts candidate
              ON candidate.conversation_id = conversation.id
            JOIN evaluation_questions question
              ON question.id = candidate.question_id
            JOIN evaluation_runs run
              ON run.id = question.run_id
            WHERE grant_row.id = 'cg_eval_' || md5(conversation.id || ':' || run.owner_user_id)
              AND grant_row.conversation_id = conversation.id
              AND grant_row.grantee_type = 'user'
              AND grant_row.grantee_id = run.owner_user_id
              AND grant_row.access_level = 'viewer'
              AND grant_row.grant_source = 'conversation_access_share'
            """
        )
    )
