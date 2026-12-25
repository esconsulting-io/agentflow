"""Step 2 import names. Keep this leaf usable by config without loading the framework."""

PREFIXES = {
    "framework": "agentflow_core",
    **{name: f"agentflow_core.{name}" for name in ("app", "config", "migrations", "sandbox")},
    **{
        name: f"agentflow_core.bundled.{name}"
        for name in (
            "agents",
            "connection_providers",
            "tools",
            "prompts",
            "skills",
            "artifacts",
            "content_packs",
            "knowledge_bases",
            "eval_datasets",
            "eval_environments",
        )
    },
}
PRODUCT_SCRIPTS = (
    "activate_catalog_ownership",
    "audit_artifact_catalog_collisions",
    "audit_kb_binding_canonicalization",
    "audit_kb_icon_migration",
    "audit_kb_source_objects",
    "audit_tenant_labels",
    "audit_tenant_migration_heads",
    "audit_workload_readiness",
    "backfill_kb_extractions",
    "backfill_llm_parameters",
    "backfill_primary_metrics",
    "backfill_principal_display_profiles",
    "backfill_usage_summary",
    "check_database",
    "create_tenant_bucket",
    "check_sandbox",
    "cleanup_tenant",
    "cleanup_test_kbs",
    "count_dead_tool_credential_keys",
    "db_downgrade",
    "db_migrate",
    "doctor",
    "fetch_pyodide_assets",
    "inspect_agent",
    "inspect_artifact",
    "kb_owner_inventory",
    "migrate_tenants",
    "prefetch_semantic_model",
    "quarantine_legacy_kb_uploads",
    "reasoning_effort_inventory",
    "reconcile_provider_costs",
    "recover_funder_authority",
    "recover_kb_purge",
    "reindex_system_kbs",
    "release_stuck_maintenance_claims",
    "report_database_query_telemetry",
    "run_reporting_worker",
    "run_slack_socket_worker",
    "sandbox_credential_inventory",
    "sync_system_catalog",
    "wipe_conversation_data",
)
EXACT = {
    "main": "agentflow_core.main",
    **{f"scripts.{name}": f"agentflow_core.scripts.{name}" for name in PRODUCT_SCRIPTS},
}
MOVED = frozenset(PREFIXES) | {"main", "scripts"}


def new_name(name: str) -> str:
    root, dot, tail = name.partition(".")
    return EXACT.get(name, PREFIXES.get(root, root) + dot + tail)


def old_name(name: str) -> str:
    # The bootstrap and content container have no legacy equivalents.
    if name in {__package__, __name__, f"{__package__}.bundled", f"{__package__}._migration_imports"}:
        return name
    for old, new in EXACT.items():
        if name == new:
            return old
    # Specific packages take precedence over the flattened framework.
    for old, new in reversed(PREFIXES.items()):
        if name == new or name.startswith(new + "."):
            return old + name[len(new) :]
    return name


def runtime_name(name: str) -> str:
    """Resolve either spelling to the tree that owns the file at this stage."""
    old = old_name(name)
    return new_name(old) if old.partition(".")[0] in MOVED else old
