"""Backfill candidate answers from their persisted final assistant trace."""

from alembic import op
import sqlalchemy as sa

revision = "0256_backfill_evaluation_candidate_answers"
down_revision = "0255_evaluation_candidate_reasoning"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE evaluation_candidate_attempts AS attempt
            SET candidate_answer = part.content
            FROM conversation_parts AS part
            WHERE attempt.status = 'completed'
              AND attempt.candidate_answer IS NULL
              AND attempt.conversation_id = part.conversation_id
              AND part.part_type = 'agent_text'
              AND part.extra_metadata->>'final_response' = 'true'
              AND part.extra_metadata->>'trace_phase_name' = 'text_output'
              AND (
                  SELECT count(*)
                  FROM conversation_parts AS final_part
                  WHERE final_part.conversation_id = attempt.conversation_id
                    AND final_part.part_type = 'agent_text'
                    AND final_part.extra_metadata->>'final_response' = 'true'
                    AND final_part.extra_metadata->>'trace_phase_name' = 'text_output'
              ) = 1
            """
        )
    )


def downgrade() -> None:
    # Keep backfilled snapshots; 0254 refuses to discard non-null answers.
    pass
