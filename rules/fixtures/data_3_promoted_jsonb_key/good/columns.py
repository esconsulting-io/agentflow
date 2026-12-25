import sqlalchemy as sa

from agentflow_core.database.migration_models import Attachment, BatchJob, ConversationRun

PENDING = sa.text("SELECT id FROM batch_jobs WHERE operation = 'kb_ingest' AND metadata->>'tenant_id' = :t")
LOCKED = "UPDATE tools SET name=:name WHERE revision = :v"
STOP = "SELECT 1 FROM conversation_runs run WHERE run.retained_stop_job_id = :id AND run.extra_metadata->>'note' = ''"
# llm_usage_events.metadata has its own 'operation' key.
EMBEDDING = "SELECT id FROM llm_usage_events event WHERE COALESCE(event.metadata ->> 'operation', '') = 'embedding'"


def by_agent(agent_id: str, config: dict):
    in_memory = config["operation"]
    return sa.select(BatchJob.id).where(
        BatchJob.operation == in_memory,
        ConversationRun.agent_id == agent_id,
        Attachment.extra_metadata["agent_id"].as_string() == agent_id,
    )
