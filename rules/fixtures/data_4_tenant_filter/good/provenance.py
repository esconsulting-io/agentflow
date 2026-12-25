import sqlalchemy as sa

from agentflow_core.database.migration_models import LLMUsageEvent

# Provenance columns (PROVENANCE in rules/data_4_tenant_identity.py) may be read and filtered.
LEDGER = "SELECT SUM(cost_usd) FROM llm_usage_events WHERE tenant_name = :tenant AND created_at >= :since"
EVIDENCE = """
    SELECT p.phase
    FROM provider_attempt_evidence p
    WHERE p.tenant_name = :tenant AND p.usage_event_key = :key FOR UPDATE OF p
"""


def ledger_rows(tenant: str):
    return sa.select(LLMUsageEvent.id).where(LLMUsageEvent.tenant_name == tenant)


def summary(bounded: str):
    return f"""
        SELECT covered_before FROM usage_summary_hour_state
        WHERE tenant_name = :tenant {bounded}
    """
