"""Persist an exact running LLM cost total per conversation.

Revision ID: 0164_conversation_total_cost
Revises: 0163_agent_owned_chat_defaults
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0164_conversation_total_cost"
down_revision = "0163_agent_owned_chat_defaults"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column(
            "total_cost_usd",
            sa.Numeric(20, 8),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE conversations
            ADD CONSTRAINT check_conversations_total_cost_non_negative
            CHECK (total_cost_usd >= 0)
            NOT VALID;

            ALTER TABLE llm_usage_events
            ADD CONSTRAINT check_llm_usage_events_conversation_id
            CHECK (conversation_id IS NULL OR (conversation_id <> '' AND conversation_id = btrim(conversation_id)))
            NOT VALID;
            """
        )
    )

    # The aggregate is a database invariant on the authoritative usage ledger.
    # The ledger is populated asynchronously through the existing outbox, so
    # this adds no work to the model response path. A trigger also keeps rolling
    # deployments exact because older application processes use the same table.
    op.execute(
        sa.text(
            """
            CREATE FUNCTION apply_conversation_usage_cost()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                UPDATE conversations
                SET total_cost_usd = total_cost_usd + NEW.total_cost_usd
                WHERE id = NEW.conversation_id;

                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER llm_usage_events_conversation_cost
            AFTER INSERT ON llm_usage_events
            FOR EACH ROW
            WHEN (NEW.conversation_id IS NOT NULL)
            EXECUTE FUNCTION apply_conversation_usage_cost();
            """
        )
    )
    op.execute(
        sa.text(
            """
            ALTER TABLE conversations
            VALIDATE CONSTRAINT check_conversations_total_cost_non_negative;

            ALTER TABLE llm_usage_events
            VALIDATE CONSTRAINT check_llm_usage_events_conversation_id;
            """
        )
    )

    # The ledger is authoritative. Pending outbox rows land after this
    # transaction and are incremented by the trigger exactly once.
    op.execute(
        sa.text(
            """
            WITH conversation_costs AS (
                SELECT conversation_id, SUM(total_cost_usd) AS total_cost_usd
                FROM llm_usage_events
                WHERE conversation_id IS NOT NULL
                GROUP BY conversation_id
            )
            UPDATE conversations
            SET total_cost_usd = conversation_costs.total_cost_usd
            FROM conversation_costs
            WHERE conversations.id = conversation_costs.conversation_id
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TRIGGER IF EXISTS llm_usage_events_conversation_cost ON llm_usage_events"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS apply_conversation_usage_cost()"))
    op.drop_constraint(
        "check_llm_usage_events_conversation_id",
        "llm_usage_events",
        type_="check",
    )
    op.drop_constraint(
        "check_conversations_total_cost_non_negative",
        "conversations",
        type_="check",
    )
    op.drop_column("conversations", "total_cost_usd")
