"""Make interim wake admission part of the durable message publication transaction."""

from alembic import op

revision = "0391_conversation_wake_budget"
down_revision = "0390_evaluation_judge_contract"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '5min'")
    op.execute("""
        CREATE TABLE conversation_wake_budgets (
            conversation_id varchar(255) NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            chain_id text NOT NULL DEFAULT '',
            PRIMARY KEY(conversation_id,chain_id),
            wake_count bigint NOT NULL CONSTRAINT check_conversation_wake_budget_positive CHECK(wake_count>=1),
            expires_at timestamptz NOT NULL
        )
    """)
    op.create_index("idx_conversation_wake_expiry", "conversation_wake_budgets", ["expires_at"])
    # Use accepted publications from both durable sources. A gap of sixteen
    # minutes starts another burst, regardless of the configured count limit.
    op.execute("""
        WITH publications AS (
            SELECT conversation_id, '' AS chain_id, id, started_at AT TIME ZONE 'UTC' AS sent_at
            FROM conversation_parts
            WHERE extra_metadata->>'message_kind'='child_agent_message'
                AND extra_metadata->>'message_direction'='to_parent'
            UNION ALL
            SELECT c.id, j.metadata->'config'->>'wake_chain_id', j.id, j.created_at
            FROM batch_jobs j
            JOIN conversations c ON c.id=j.metadata->'config'->>'conversation_id'
            WHERE j.metadata->>'operation'='agent_message_wake'
        ), recent AS (
            SELECT *, lag(sent_at) OVER wake_order AS newer_at
            FROM publications
            WINDOW wake_order AS (PARTITION BY conversation_id,chain_id ORDER BY sent_at DESC,id DESC)
        ), bursts AS (
            SELECT *,count(*) FILTER(WHERE newer_at-sent_at>interval '960 seconds')
                OVER(PARTITION BY conversation_id,chain_id ORDER BY sent_at DESC,id DESC) AS gaps
            FROM recent
        )
        INSERT INTO conversation_wake_budgets(conversation_id,chain_id,wake_count,expires_at)
        SELECT conversation_id,chain_id,count(*),max(sent_at)+interval '960 seconds'
        FROM bursts WHERE gaps=0 GROUP BY conversation_id,chain_id
        HAVING max(sent_at)>clock_timestamp()-interval '960 seconds'
    """)


def downgrade() -> None:
    raise RuntimeError("Drain interim wakes before a coordinated rollback; retain durable wake-budget evidence")
