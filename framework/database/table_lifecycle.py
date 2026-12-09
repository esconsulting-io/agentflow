"""How each tenant table stops growing (rulebook DATA-7).

Every table in ``Base.metadata`` has exactly one entry here, and ``scripts/check_table_lifecycle.py`` fails CI when a
table is missing, an entry names a table that no longer exists, a cascade does not match a real ``ON DELETE CASCADE``
foreign key, or a retention entry names a job type that is not scheduled. The self-host retention guide
(``docs/table-retention.md``) is generated from these entries.

The kinds:

- :class:`Retention`: a scheduled job (``job_type``) or a worker loop (``loop``, ``path:function``) deletes rows once
  ``clock`` is older than the window. ``clock`` is a column of the table, or ``table.column`` when the rows go with
  another table's rows (content-addressed blobs swept once nothing references them).
- :class:`Cascade`: rows go when their parent row goes (``ON DELETE CASCADE``), and the parent has a lifecycle.
- :class:`Bounded`: the row count is bounded by something else (one row per tenant, per user, per catalog entry,
  or rows replaced in place), so it never grows with traffic.
- :class:`Keep`: rows grow with use and are kept on purpose (a ledger, an audit trail, user content the user
  deletes). ``reason`` says why; self-hosters size storage from it.
- :class:`Unbounded`: grows with traffic and nothing deletes it yet. This is debt: each one names the follow-up
  that adds its reaper, and the list may only shrink.

The module imports nothing from the application so the check and the docs generator stay cheap.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Retention:
    clock: str
    window: str
    job_type: str = ""
    loop: str = ""


@dataclass(frozen=True, slots=True)
class Cascade:
    parent: str


@dataclass(frozen=True, slots=True)
class Bounded:
    by: str


@dataclass(frozen=True, slots=True)
class Keep:
    reason: str


@dataclass(frozen=True, slots=True)
class Unbounded:
    growth: str
    follow_up: str


Lifecycle = Retention | Cascade | Bounded | Keep | Unbounded

TABLE_LIFECYCLE: dict[str, Lifecycle] = {
    # docs/integrations/audit.md:9; services/admin_audit_log_service.py:37
    "admin_audit_events": Keep(
        reason="Tenant admin audit trail: one row per audited admin/integration mutation, kept for audit.",
    ),
    "agent_artifacts": Cascade(parent="agents"),  # assignment/config rows per agent
    "agent_definition_versions": Cascade(parent="agents"),  # revision history of one agent
    "agent_guardrails": Cascade(parent="agents"),  # assignment/config rows per agent
    "agent_knowledge_bases": Cascade(parent="agents"),  # assignment/config rows per agent
    "agent_lab_source_changes": Cascade(parent="agents"),  # one row per Lab-applied change to one agent
    # orphan sweep framework/workers/scheduled_job_handlers.py:198
    "agent_lab_trace_phase_blobs": Retention(
        job_type="agent_lab_trace_phase_reaper",
        clock="conversation_parts.started_at",
        window="AGENT_LAB_TRACE_PHASE_RETENTION_DAYS (default 21 days); content-addressed, swept once unreferenced",
    ),
    # scheduled_job_handlers.py:184 (parts, cascades) and :192 (orphans)
    "agent_lab_trace_phase_payloads": Retention(
        job_type="agent_lab_trace_phase_reaper",
        clock="conversation_parts.started_at",
        window="AGENT_LAB_TRACE_PHASE_RETENTION_DAYS (default 21 days)",
    ),
    "agent_mcp_exposures": Cascade(parent="agents"),  # one exposure per agent; exposure_service.py:143
    # insert framework/agent_mcp/grant_service.py:170; no delete. Low (human-driven) rate
    "agent_mcp_grants": Unbounded(
        growth="one row per OAuth authorization of an MCP client against an exposed agent; revoked/expired kept",
        follow_up="delete grants revoked or refresh-expired > 30 days once no uncertain run marker needs them",
    ),
    # worker loop, not a job type: lifespan._run_conversation_run_reaper -> agent_mcp/run_service.py:211
    "agent_mcp_runs": Retention(
        loop="app/lifespan.py:_run_conversation_run_reaper",
        clock="updated_at",
        window="RUN_RETENTION_DAYS (30 days); uncertain failures kept until grant revoked",
    ),
    "agent_mcp_servers": Cascade(parent="agents"),  # assignment/config rows per agent
    "agent_skills": Cascade(parent="agents"),  # assignment/config rows per agent
    "agent_subagents": Cascade(parent="agents"),  # assignment/config rows per agent
    "agent_tools": Cascade(parent="agents"),  # assignment/config rows per agent
    "agents": Bounded(by="authored agent definitions (admin/user created, system seeded); deleted explicitly"),
    "approval_dispatch_waits": Cascade(parent="batch_jobs"),  # one wait per parked approval job
    "artifact_definition_versions": Cascade(parent="artifacts"),  # revision history of one artifact type
    "artifact_instances": Cascade(parent="conversations"),
    "artifacts": Bounded(by="authored artifact type definitions; deleted explicitly"),
    # insert framework/database/postgresql.py:3242; no delete site anywhere
    "attachments": Unbounded(
        growth="one row per uploaded file; conversation delete only SETs NULL, so rows outlive their conversation",
        follow_up="delete attachment rows (and stored objects) whose conversation is gone, then on conversation delete",
    ),
    "batch_job_items": Cascade(parent="batch_jobs"),
    # insert framework/batch/job_store.py:615; only explicit user delete job_store.py:3027
    "batch_jobs": Unbounded(
        growth="one row per background job (KB ingestion, evals, approvals, Teams turns, weekly system_kb_reindex)",
        follow_up="reap terminal jobs older than 30 days, batched, skipping jobs pinned by receipts/deletion fences",
    ),
    "brand_profile": Bounded(by="singleton brand profile per tenant"),  # migration_models.py:4328
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_capacity_grants": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    # framework/budget/audit.py:82
    "budget_change_audit": Keep(reason="Budget/cap change audit: one row per admin budget change, kept for audit."),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_counter_events": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    "budget_cutover_rebuild_receipts": Bounded(by="one row per funder cutover rebuild run (one-time operator cutover)"),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_dimension_set_members": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_dimension_sets": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    "budget_funding_provider": Bounded(by="one row per tenant"),  # framework/budget/funder_runtime.py:69
    # Written once by migration 0195; nothing at runtime references it.
    "budget_legacy_capture": Bounded(by="one-time capture written by migration 0195; no runtime writer"),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_monthly_balances": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    # migrations/versions/0388_budget_opening_ledger.py:1,102
    "budget_opening_attempts": Keep(
        reason="Opening ledger captured once by migration 0388; immutable financial evidence.",
    ),
    # migrations/versions/0388_budget_opening_ledger.py:1,102
    "budget_opening_receipts": Keep(
        reason="Opening ledger captured once by migration 0388; immutable financial evidence.",
    ),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_operation_counters": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_operations": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    "budget_policy_active": Bounded(by="one row per budget policy"),  # framework/budget/policy_store.py:128
    # framework/budget/policy_store.py:111
    "budget_policy_versions": Keep(reason="Budget policy history: one row per saved policy version, kept for audit."),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "budget_projection_cursors": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    "budget_redis_state": Bounded(by="singleton row seeded by migration 0195; no runtime writer"),
    "budget_reporting_lineage_members": Cascade(parent="budget_reporting_lineages"),
    "budget_reporting_lineages": Bounded(by="single legacy lineage seeded by migration 0212; no runtime writer"),
    "budget_schema_state": Bounded(by="singleton row seeded by migration 0195; no runtime writer"),
    # Seeded by migration; no runtime writer (framework/budget/reporting.py only reads it).
    "budget_subjects": Bounded(by="distinct budget subjects; seeded by migration 0212, no runtime writer"),
    "budget_warning_deliveries": Cascade(parent="conversations"),  # at most one per warning threshold per conversation
    # worker loop, not a job type: app/lifespan.py:643 -> framework/tools/result_cache.py:299
    "cached_results": Retention(
        loop="app/lifespan.py:_run_expired_cache_cleanup",
        clock="expires_at",
        window="row TTL (expires_at), swept hourly in batches of 1000",
    ),
    # docs/deployment.md:1294
    "catalog_origin_receipts": Keep(reason="Append-only, content-free creation receipt per audited catalog create."),
    # migration_models.py ck_catalog_owner_activation_singleton
    "catalog_ownership_activation": Bounded(by="singleton (CHECK id = 1)"),
    # scheduled_job_handlers.py handle_client_request_fence_reaper, after the fence's admissions are gone
    "client_request_cancellation_fences": Retention(
        job_type="client_request_fence_reaper",
        clock="created_at",
        window="CLIENT_REQUEST_FENCE_RETENTION_DAYS (default 7 days) once no admission remains; the replay window",
    ),
    # scheduled_job_handlers.py handle_client_request_fence_reaper; open admissions are never aged out
    "client_request_execution_admissions": Retention(
        job_type="client_request_fence_reaper",
        clock="drained_at",
        window="CLIENT_REQUEST_FENCE_RETENTION_DAYS (default 7 days) after the producer drained or was recovered and "
        "any stop was confirmed",
    ),
    # framework/connections/oauth_broker.py:279
    "connection_oauth_states": Bounded(by="in-flight OAuth flows; expired rows swept when the next flow starts"),
    # framework/connections/store.py:471
    "connections": Bounded(by="connected accounts per user/provider; replaced in place, deleted on disconnect"),
    "conversation_citation_handles": Cascade(parent="conversations"),
    "conversation_context_refs": Cascade(parent="conversations"),
    "conversation_grants": Cascade(parent="conversations"),
    "conversation_maintenance_epoch": Bounded(by="singleton"),
    "conversation_maintenance_progress": Cascade(parent="conversations"),
    "conversation_markers": Cascade(parent="conversations"),
    # debug phase parts also reaped by agent_lab_trace_phase_reaper framework/workers/scheduled_job_handlers.py:184
    "conversation_parts": Cascade(parent="conversations"),
    # trigger-upserted, one row per part/metric/run (0409)
    "conversation_recovery_changes": Cascade(parent="conversations"),
    "conversation_root_turn_leases": Cascade(parent="conversations"),  # one row per conversation (PK conversation_id)
    "conversation_run_callbacks": Cascade(parent="conversation_runs"),
    "conversation_runs": Cascade(parent="conversations"),
    "conversation_system_prompt_uses": Cascade(parent="conversation_system_prompts"),
    "conversation_system_prompts": Cascade(parent="conversations"),
    "conversation_topic_assignments": Cascade(parent="conversations"),
    "conversation_topic_progress": Cascade(parent="conversations"),
    "conversation_topic_settings": Bounded(by="singleton"),
    "conversation_topics": Bounded(by="capped by conversation_topic_settings.max_topics"),
    "conversation_untrusted_content": Cascade(parent="conversations"),
    "conversation_user_state": Cascade(parent="conversations"),
    # framework/workers/scheduled_job_handlers.py:252 (LIMIT 10000 per tick)
    "conversation_wake_budgets": Retention(
        job_type="conversation_wake_budget_reaper",
        clock="expires_at",
        window="_WAKE_COUNT_TTL_SECONDS (960 s after the last wake)",
    ),
    # framework/services/conversation_service.py:972
    "conversations": Keep(reason="User conversations: grow with use, deleted by the owner; dependents cascade."),
    "core_memory_withdrawals": Bounded(by="one row per memory scope (revision upserted)"),
    # framework/integrations/custom_api_service.py:295
    "custom_api_integrations": Bounded(by="authored integrations; soft-deleted rows (deleted_at) are kept"),
    "evaluation_candidate_attempts": Cascade(parent="evaluation_questions"),
    "evaluation_environment_sessions": Cascade(parent="conversations"),
    "evaluation_judge_attempts": Cascade(parent="evaluation_candidate_attempts"),
    "evaluation_judge_reviews": Cascade(parent="evaluation_judge_attempts"),
    # migration_models.py:419: reserves a create key "including after the set is deleted"
    "evaluation_question_set_create_receipts": Keep(
        reason="Question-set create idempotency receipts, kept as tombstones after the set is deleted.",
    ),
    "evaluation_question_set_items": Cascade(parent="evaluation_question_sets"),
    # framework/services/evaluation_run_service.py:1726
    "evaluation_question_sets": Keep(reason="User-authored eval datasets; deleted explicitly by the owner."),
    "evaluation_questions": Cascade(parent="evaluation_runs"),
    # docs/product-evaluation-cli.md:154
    "evaluation_request_receipts": Keep(
        reason="Eval request idempotency receipts, kept as tombstones after run removal.",
    ),
    # No delete path in core; evaluation_request_receipts expects explicit run removal (migration 0419).
    "evaluation_runs": Unbounded(
        growth="one row per Lab evaluation run started, with its evidence rows (cascade)",
        follow_up="add explicit run removal (receipts already outlive it) or a retention window for finished runs",
    ),
    # insert framework/services/execution_service.py:346 -> postgresql.py:3124; no delete
    "execution_metrics": Unbounded(
        growth="one row per agent/executable run; conversation delete only SETs NULL",
        follow_up="reap metrics older than 90 days (or whose conversation is gone), batched",
    ),
    "foreground_approval_checkpoints": Cascade(parent="conversation_runs"),
    "foreground_continuations": Cascade(parent="conversation_runs"),
    # docs/funder-redis-authority.md:70
    "funder_attempt_bindings": Keep(
        reason="Funder attempt bindings: one row per funded provider attempt; immutable ledger.",
    ),
    # docs/funder-redis-authority.md:70
    "funder_authorities": Keep(reason="One funder authority per budget subject per month; financial state kept."),
    # docs/funder-redis-authority.md:50
    "funder_delivery_events": Keep(reason="Immutable funder delivery events, one per settlement/adjustment delivery."),
    # framework/budget/funder_enrollment_requests.py:185
    "funder_enrollment_requests": Bounded(by="pending enrollment requests; deleted once enrolled"),
    # docs/funder-redis-authority.md:67
    "funder_period_retirements": Keep(reason="One row per closed-month receipt retirement run; financial evidence."),
    # framework/budget/funder_policy_changes.py:173
    "funder_policy_changes": Keep(reason="Funder cap/policy change log: one row per change; audit evidence."),
    # migrations/versions/0225_funder_ledger_cutover.py:1
    "funder_rebuild_runs": Keep(reason="One row per funder ledger rebuild; retains the aggregate used to publish."),
    "goal_continuations": Cascade(parent="goal_runs"),
    "goal_criteria": Cascade(parent="goal_runs"),
    "goal_events": Cascade(parent="goal_runs"),  # journal of one goal; ends with the goal
    "goal_runs": Cascade(parent="conversations"),
    "guardrail_assignment_runtime_backfill": Bounded(by="one-time backfill state from migration 0158"),
    "guardrail_runtime_catalog_backfill": Bounded(by="one-time backfill state from migration 0158"),
    "guardrails": Bounded(by="guardrail catalog entries (system seeded + workspace authored)"),
    # framework/database/sql_managed_schema.py (no runtime writer)
    "historical_exposure_exclusions": Keep(reason="Operator-approved exposure exclusions; financial audit evidence."),
    # framework/database/sql_managed_schema.py (no runtime writer)
    "historical_exposure_holds": Keep(reason="Operator-approved exposure holds; financial audit evidence."),
    # migrations/versions/0448_tenant_icon_assets.py:32
    "icon_asset_references": Bounded(by="trigger mirror of icon selections; rows go with the referencing row"),
    "icon_assets": Bounded(by="uploaded tenant icons; deleted explicitly"),  # app/endpoints/icons.py:155
    "integration_action_requests": Cascade(parent="conversations"),
    # framework/integrations/failure_ledger.py:78
    "integration_failure_ledger": Bounded(by="one row per user/entry/agent; upserted, cleared on success"),
    "kb_documents": Cascade(parent="knowledge_bases"),
    "kb_source_files": Cascade(parent="knowledge_bases"),
    # migrations/versions/0389_knowledge_base_purge_receipts.py:1
    "knowledge_base_deletions": Keep(reason="Logical KB deletion receipt, one per deleted KB; retained by design."),
    # migrations/versions/0404_kb_object_deletion_receipts.py
    "knowledge_base_object_deletions": Keep(
        reason="Physical KB object purge receipt, one per purge; retained by design.",
    ),
    # framework/knowledge/kb_storage_writes.py:151
    "knowledge_base_storage_writes": Bounded(by="in-flight KB object write intents; deleted when the write settles"),
    # framework/knowledge/kb_lifecycle.py:118
    "knowledge_bases": Keep(reason="User/system knowledge bases; deleted explicitly, chunks and sources cascade."),
    # framework/database/sql_managed_schema.py:529
    "legacy_attempt_cutoff": Keep(reason="Legacy attempt cutoff captured once by migration 0231; retained evidence."),
    "legacy_estimate_conflict_archive": Keep(
        reason="One-time archive from migration 0235; retained financial evidence.",
    ),
    "legacy_usage_outbox_archive": Keep(reason="One-time archive from migration 0230; retained financial evidence."),
    "llm_configurations": Bounded(by="one row per provider configuration; soft-deleted rows (deleted_at) are kept"),
    # docs/agent-lab-provenance.md:127 retained with the conversation
    "llm_parameter_receipts": Cascade(parent="conversations"),
    # framework/workers/scheduled_job_handlers.py:151
    "llm_request_blobs": Retention(
        job_type="llm_request_snapshot_reaper",
        clock="llm_request_snapshots.created_at",
        window="LLM_REQUEST_SNAPSHOT_RETENTION_DAYS (default 30 days); content-addressed, swept once unreferenced",
    ),
    # framework/workers/scheduled_job_handlers.py:146
    "llm_request_snapshots": Retention(
        job_type="llm_request_snapshot_reaper",
        clock="created_at",
        window="LLM_REQUEST_SNAPSHOT_RETENTION_DAYS (default 30 days)",
    ),
    # docs/funder-redis-authority.md:27
    "llm_usage_adjustments": Keep(reason="Append-only usage adjustments; immutable ledger."),
    # docs/usage-attribution.md:24
    "llm_usage_events": Keep(reason="Usage ledger: one row per provider request; immutable, reports rebuild from it."),
    "mcp_credentials": Cascade(parent="mcp_servers"),
    # framework/mcp/oauth_flow.py:674,857
    "mcp_oauth_states": Bounded(by="in-flight MCP OAuth flows; expired rows swept when the next flow starts"),
    "mcp_registered_oauth_clients": Cascade(parent="mcp_servers"),
    "mcp_servers": Bounded(by="configured MCP servers; deleted explicitly"),  # framework/mcp/service.py:1238
    "mcp_user_tool_access": Cascade(parent="mcp_servers"),
    # framework/database/_memory_mixin.py:986. Note: valid_until-expired rows are filtered, never purged
    "memories": Keep(reason="User/agent memories; deleted by the user or memory tools."),
    "mention_type_availability": Bounded(by="one row per mention type"),
    "mention_types": Bounded(by="mention type catalog entries"),
    "nonblocking_questions": Cascade(parent="conversations"),
    # framework/services/outbox_service.py:261; docs/outbox-recovery.md:56
    "persistence_outbox": Bounded(by="pending intents; deleted on apply. Parked/exhausted rows are kept for operators"),
    "persistence_outbox_llm_usage": Cascade(parent="persistence_outbox"),  # usage columns of one outbox row
    "principal_display_profiles": Bounded(by="one row per principal per scope partition (upserted)"),
    "prompt_block_definition_versions": Cascade(parent="prompt_blocks"),
    "prompt_blocks": Bounded(by="prompt block catalog (shared + agent-owned; agent-owned cascade from agents)"),
    "prompt_configs": Cascade(parent="agents"),  # assignment/config rows per agent
    # framework/billing/attempt_evidence.py:58; docs/funder-redis-authority.md:70
    "provider_attempt_evidence": Keep(
        reason="Provider dispatch evidence: one row per provider attempt; financial ledger.",
    ),
    # framework/billing/attempt_evidence.py:100
    "provider_attempt_transitions": Keep(
        reason="Phase transitions of each provider attempt; immutable financial evidence.",
    ),
    # framework/database/sql_managed_schema.py:540
    "rejected_admission_usage_archive": Keep(
        reason="One-time archive from migration 0236; retained financial evidence.",
    ),
    # framework/services/runtime_scope_policy_snapshot_service.py:60 (batched)
    "runtime_session_generations": Retention(
        job_type="runtime_scope_policy_snapshot_reaper",
        clock="expires_at",
        window="RUNTIME_POLICY_RETENTION (30 days past expires_at), once no snapshot references the family",
    ),
    "runtime_session_scope_members": Cascade(parent="runtime_session_snapshots"),
    # framework/services/runtime_scope_policy_snapshot_service.py:50 (batched)
    "runtime_session_snapshots": Retention(
        job_type="runtime_scope_policy_snapshot_reaper",
        clock="expires_at",
        window="RUNTIME_POLICY_RETENTION (30 days past expires_at)",
    ),
    "sandbox_credential_policy": Bounded(by="singleton"),
    "sandbox_credential_workflow_proofs": Cascade(parent="tools"),  # one row per tool
    "sandbox_legacy_credential_grants": Cascade(parent="tools"),  # seeded by migration 0393, only shrinks
    # scheduled_job_handlers.py handle_scheduled_job_execution_reaper
    "scheduled_job_executions": Retention(
        job_type="scheduled_job_execution_reaper",
        clock="completed_at",
        window="SCHEDULED_JOB_EXECUTION_RETENTION_DAYS (default 7 days); each job's latest failure is kept",
    ),
    "scheduled_jobs": Bounded(by="one row per (tenant, job_type)"),  # framework/workers/scheduled_job_handlers.py:69
    "scoped_config_overrides": Bounded(by="one row per configured scope"),
    "scoped_resource_bindings": Bounded(by="one row per scope/resource binding"),
    "skill_definition_versions": Cascade(parent="skills"),
    "skill_files": Cascade(parent="skills"),
    "skills": Bounded(by="skill catalog entries; deleted explicitly"),
    "slack_bots": Bounded(by="one row per Slack bot binding"),
    # scheduled_job_handlers.py handle_slack_event_receipt_reaper
    "slack_event_receipts": Retention(
        job_type="slack_event_receipt_reaper",
        clock="received_at",
        window="SLACK_EVENT_RECEIPT_RETENTION_DAYS (default 7 days) once processed, failed or ignored",
    ),
    "slack_installations": Bounded(by="one row per bot per Slack workspace"),  # slack_integration_service.py:1113
    # framework/services/slack_integration_service.py:685
    "slack_oauth_states": Bounded(by="in-flight Slack OAuth flows; expired rows swept when the next flow starts"),
    "slack_thread_bindings": Cascade(parent="conversations"),
    # framework/slack/user_links.py:215
    "slack_user_link_oauth_states": Bounded(
        by="in-flight link flows; consumed, expired rows swept when the next starts",
    ),
    "slack_user_links": Bounded(by="one row per linked Slack user"),
    "slack_workspace_access": Bounded(by="one row per Slack workspace"),
    # migrations/versions/0252_tenant_catalog_readiness.py:27
    "system_catalog_state": Bounded(by="singleton (CHECK id = 1)"),
    "teams_bots": Bounded(by="one row per Teams bot binding"),
    # insert framework/teams/jobs.py:92; no delete
    "teams_threads": Unbounded(
        growth="one row per Microsoft Teams thread the bot is addressed in",
        follow_up="delete threads idle > 30 days with no active job",
    ),
    "teams_user_links": Cascade(parent="teams_bots"),
    "tenant_config": Bounded(by="singleton tenant configuration"),
    "tenant_mappings": Bounded(by="one row per external scope mapping"),
    # migrations/versions/0208_tenant_month_spend_counter.py:128
    "tenant_month_spend": Keep(reason="Trigger-maintained spend counter: one row per user/principal per month."),
    "tool_definition_versions": Cascade(parent="tools"),
    # docs/tool-replay-safety.md:45
    "tool_operation_receipts": Keep(
        reason="Replay-safety tombstone per side-effecting tool operation; must not be TTL'd.",
    ),
    "tools": Bounded(by="tool catalog entries; archived or deleted explicitly"),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "usage_daily_rollups": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    # No writer in framework/, app/ or migrations: stays empty. Dropping it is a follow-up.
    "usage_rollup_events": Bounded(by="no runtime writer: dormant 0195 provider-extensible budget schema"),
    # framework/billing/usage_summary.py:236
    "usage_summary_daily": Keep(
        reason="Daily usage report rows per dimension; rebuildable from the ledger, kept for history.",
    ),
    # framework/billing/usage_summary.py:248
    "usage_summary_dirty": Bounded(by="dirty-day/hour markers; deleted when the summary refreshes"),
    "usage_summary_hour_state": Bounded(by="one row per tenant"),
    # framework/billing/usage_summary.py:253
    "usage_summary_hourly": Bounded(by="live-day hour cache; usage_summary_daily deletes a day's hours on publish"),
    "usage_summary_state": Bounded(by="one row per tenant"),
    "user_budget_config": Bounded(by="one row per user"),
    "user_settings": Bounded(by="one row per user"),
    # framework/database/_wiki_mixin.py:791; also capped at 5 edit versions per page (_wiki_mixin.py:124)
    "wiki_page_versions": Retention(
        job_type="wiki_page_version_reaper",
        clock="recorded_at",
        window="WIKI_PAGE_VERSION_RETENTION_DAYS (30 days)",
    ),
    # framework/database/_wiki_mixin.py:519
    "wiki_pages": Keep(reason="Personal wiki pages; user content deleted explicitly by the owner."),
}
