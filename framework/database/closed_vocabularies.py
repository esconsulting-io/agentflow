"""Closed vocabularies stored in string columns, each declared once (CQ-035, rulebook DATA-1).

The ORM CHECK constraints in ``migration_models`` and the code that writes these columns both read these tuples, so
the database and the code cannot drift. ``CLOSED_VOCABULARY_COLUMNS`` lists every column a CHECK must cover;
``tests/unit/database/test_closed_vocabularies.py`` holds the schema to it. Adding a value is a migration that
replaces the column's CHECK.
"""

from __future__ import annotations

BATCH_JOB_STATUS_VALUES: tuple[str, ...] = (
    "queued",
    "processing",
    "submitted",
    "submission_unknown",
    "completed",
    "failed",
    "cancelled",
)
BATCH_JOB_ITEM_STATUS_VALUES: tuple[str, ...] = ("pending", "processing", "completed", "failed", "cancelled")
SCHEDULED_JOB_EXECUTION_STATUS_VALUES: tuple[str, ...] = ("queued", "running", "completed", "failed")
# Who a usage row is charged to: the canonical principal kind (framework.identity.principal.PrincipalKind).
USAGE_PRINCIPAL_TYPE_VALUES: tuple[str, ...] = ("human", "service", "system")
# The scoped resource registry (framework.plugins.registry.SCOPED_RESOURCE_STRATEGIES), canonical snake_case.
SCOPED_RESOURCE_TYPE_VALUES: tuple[str, ...] = (
    "tool",
    "mcp_server",
    "integration",
    "guardrail",
    "agent",
    "sub_agent",
    "knowledge_base",
    "artifact_type",
    "skill",
    "managed_file",
    "branding",
    "memory_policy",
)

# framework.plugins.contracts.PrincipalType: who acted, in the installation-plugin vocabulary.
AUDIT_ACTOR_PRINCIPAL_TYPE_VALUES: tuple[str, ...] = ("user", "machine", "service", "admin")
# framework.budget.policy.CounterKind.
BUDGET_COUNTER_KIND_VALUES: tuple[str, ...] = (
    "team",
    "requested_model",
    "resolved_model",
    "model_family",
    "provider",
    "operation",
    "service_tier",
    "agent",
)
# The catalog resources whose ``<kind>.create`` mutations write an origin receipt.
CATALOG_ORIGIN_RESOURCE_KIND_VALUES: tuple[str, ...] = (
    "agent",
    "artifact_type",
    "guardrail",
    "knowledge_base",
    "mcp_server",
    "prompt_block",
    "skill",
    "tool",
)
# framework.connections.store.ConnectionOwnerKind.
CONNECTION_OWNER_KIND_VALUES: tuple[str, ...] = ("user", "workspace")
# framework.models.enums.ExecutionType.
EXECUTION_TYPE_VALUES: tuple[str, ...] = ("agent", "sub_agent", "tool", "sub_tool")
# The provider-attempt transition a funder delivery settles or rejects.
FUNDER_DELIVERY_TRANSITION_PHASE_VALUES: tuple[str, ...] = ("settled", "rejected")
# The tables whose icon trigger (migration 0448) records ``TG_TABLE_NAME``.
ICON_REFERENCE_RESOURCE_TYPE_VALUES: tuple[str, ...] = (
    "agents",
    "tools",
    "knowledge_bases",
    "artifacts",
    "mention_types",
    "mcp_servers",
    "agent_definition_versions",
    "tool_definition_versions",
    "conversation_parts",
)

# (table, column) -> its vocabulary. Every entry must have an ``IN (...)`` CHECK over exactly these values.
CLOSED_VOCABULARY_COLUMNS: dict[tuple[str, str], tuple[str, ...]] = {
    ("batch_jobs", "status"): BATCH_JOB_STATUS_VALUES,
    ("batch_job_items", "status"): BATCH_JOB_ITEM_STATUS_VALUES,
    ("scheduled_job_executions", "status"): SCHEDULED_JOB_EXECUTION_STATUS_VALUES,
    ("llm_usage_events", "principal_type"): USAGE_PRINCIPAL_TYPE_VALUES,
    ("persistence_outbox_llm_usage", "usage_principal_type"): USAGE_PRINCIPAL_TYPE_VALUES,
    ("tenant_month_spend", "principal_type"): USAGE_PRINCIPAL_TYPE_VALUES,
    ("usage_summary_daily", "principal_type"): USAGE_PRINCIPAL_TYPE_VALUES,
    ("usage_summary_hourly", "principal_type"): USAGE_PRINCIPAL_TYPE_VALUES,
    ("scoped_resource_bindings", "resource_type"): SCOPED_RESOURCE_TYPE_VALUES,
    ("admin_audit_events", "actor_principal_type"): AUDIT_ACTOR_PRINCIPAL_TYPE_VALUES,
    ("budget_monthly_balances", "counter_kind"): BUDGET_COUNTER_KIND_VALUES,
    ("catalog_origin_receipts", "resource_kind"): CATALOG_ORIGIN_RESOURCE_KIND_VALUES,
    ("connections", "owner_kind"): CONNECTION_OWNER_KIND_VALUES,
    ("execution_metrics", "execution_type"): EXECUTION_TYPE_VALUES,
    ("funder_delivery_events", "transition_phase"): FUNDER_DELIVERY_TRANSITION_PHASE_VALUES,
    ("icon_asset_references", "resource_type"): ICON_REFERENCE_RESOURCE_TYPE_VALUES,
}


def sql_string_values(values: tuple[str, ...]) -> str:
    """``'a', 'b'`` for an ``IN (...)`` list; the values are code constants, never user input."""
    return ", ".join(f"'{value}'" for value in values)


def in_check(column: str, values: tuple[str, ...], *, nullable: bool = False) -> str:
    """The CHECK expression for one closed-vocabulary column."""
    check = f"{column} IN ({sql_string_values(values)})"
    return f"{column} IS NULL OR {check}" if nullable else check
