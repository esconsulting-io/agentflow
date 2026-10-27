"""Keep saved Gemini 3.5 Flash-Lite agents readable after correcting sampling support."""

from alembic import op
import sqlalchemy as sa

revision = "0264_gemini_flash_lite_sampling"
down_revision = "0263_agent_retrieval_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Google ignores Top P on this model. Retaining a previously authored value
    # would now fail strict agent hydration before a request can be dispatched.
    op.execute(
        sa.text(
            """
            UPDATE agents
            SET llm_config = (llm_config::jsonb - 'top_p')::json,
                updated_at = now()
            WHERE llm_config->>'model' = 'gemini/gemini-3.5-flash-lite'
              AND llm_config::jsonb ? 'top_p'
            """
        )
    )


def downgrade() -> None:
    # Restoring an ignored override would make the agent unreadable again.
    pass
