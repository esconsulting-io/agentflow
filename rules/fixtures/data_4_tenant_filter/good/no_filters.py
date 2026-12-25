import sqlalchemy as sa

from agentflow_core.database.migration_models import SlackOAuthState

INSERT = "INSERT INTO llm_usage_events (id, tenant_name) VALUES (:id, :tenant_name)"
CURRENT = "SELECT 1 FROM budget_operations WHERE current_database() = :tenant"


def by_state(state: str):
    return sa.select(SlackOAuthState).where(SlackOAuthState.state == state)


def principal_matches(principal, tenant: str) -> bool:
    # Comparing an in-memory principal or payload is not a database filter.
    return principal.tenant_name == tenant


def payload_matches(metadata: dict[str, str], tenant: str) -> bool:
    return metadata.get("tenant_id") == tenant


def job_matches(job, tenant: str) -> bool:
    return job.job_metadata["tenant_id"] == tenant
