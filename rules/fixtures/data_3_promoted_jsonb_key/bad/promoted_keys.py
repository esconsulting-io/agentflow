import sqlalchemy as sa

from agentflow_core.database.migration_models import BatchJob, ConversationRun

PENDING = sa.text("SELECT id FROM batch_jobs WHERE metadata->>'operation' = 'x'")  # expect: DATA-3/promoted-jsonb-key
BY_KEY = sa.text("SELECT id FROM batch_jobs j WHERE j.metadata ->> 'idempotency_key' = :k")  # expect: DATA-3/promoted-jsonb-key
LOCKED = "UPDATE tools SET name=:n WHERE (extra_metadata->>'version')::int = :v"  # expect: DATA-3/promoted-jsonb-key
STOP = "SELECT 1 FROM conversation_runs WHERE extra_metadata->'retained_stop' IS NULL"  # expect: DATA-3/promoted-jsonb-key


def by_agent(agent_id: str, table: str):
    query = f"SELECT id FROM {table} run WHERE run.extra_metadata->>'agent_id' = :a"  # expect: DATA-3/promoted-jsonb-key
    return sa.select(BatchJob.id).where(
        BatchJob.job_metadata["operation"].astext == "teams_turn",  # expect: DATA-3/promoted-jsonb-key
        ConversationRun.extra_metadata["agent_id"].astext == agent_id,  # expect: DATA-3/promoted-jsonb-key
    ), query
