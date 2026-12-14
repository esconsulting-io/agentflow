"""Built-in scheduled job handlers and the scheduled job catalog seeded into every tenant.

Each handler receives ``(tenant_id, config)`` and returns an optional JSON-serialisable result dict.
``register_all_handlers`` registers them with the scheduled job worker.

Job config keys (``scheduled_jobs.config_json``). Every key is optional; an absent key uses the default shown, and a
present key must be a positive integer unless stated otherwise:

- ``llm_request_snapshot_reaper``: ``retention_days`` (``LLM_REQUEST_SNAPSHOT_RETENTION_DAYS``).
- ``agent_lab_trace_phase_reaper``: ``retention_days`` (``AGENT_LAB_TRACE_PHASE_RETENTION_DAYS``).
- ``wiki_page_version_reaper``: ``retention_days`` (``WIKI_PAGE_VERSION_RETENTION_DAYS``).
- ``scheduled_job_execution_reaper``: ``retention_days`` (``SCHEDULED_JOB_EXECUTION_RETENTION_DAYS``).
- ``slack_event_receipt_reaper``: ``retention_days`` (``SLACK_EVENT_RECEIPT_RETENTION_DAYS``).
- ``client_request_fence_reaper``: ``retention_days`` (``CLIENT_REQUEST_FENCE_RETENTION_DAYS``).
- ``system_kb_reindex``: ``force_rebuild``, a boolean (``False``).
- ``sleep_time_memory_recovery``: ``scan_limit`` (``SLEEP_TIME_RECOVERY_SCAN_LIMIT``), the most conversations one
  tick may requeue; it caps dispatch, not the tick's read cost (see docs/maintenance-progress.md).
- ``sleep_time_maintenance_reconciliation``: ``batch_limit`` (``MAINTENANCE_RECONCILIATION_BATCH_LIMIT``) and
  ``completion_limit`` (``MAINTENANCE_RECONCILIATION_COMPLETION_LIMIT``).

Every other job type reads no config keys.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import TextClause

from config.settings import (
    AGENT_LAB_TRACE_PHASE_RETENTION_DAYS,
    CLIENT_REQUEST_FENCE_RETENTION_DAYS,
    LLM_REQUEST_SNAPSHOT_RETENTION_DAYS,
    RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE,
    RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT,
    SCHEDULED_JOB_EXECUTION_RETENTION_DAYS,
    SLACK_EVENT_RECEIPT_RETENTION_DAYS,
    settings as config_settings,
)
from framework.billing.usage_summary import handle_usage_summary_daily
from framework.conversation_topics import SCHEDULED_JOB_TYPE as CONVERSATION_TOPICS_JOB_TYPE
from framework.conversation_topics.runner import run as run_conversation_topics
from framework.database.batched_reaper import ReapResult, reap_in_batches
from framework.database.connection import get_database, tenant_write_scope
from framework.database.dml_result import affected_rows
from framework.database.queue_claim import skip_locked_claim
from framework.database.wiki_store import WIKI_PAGE_VERSION_RETENTION_DAYS, WikiStore
from framework.extensions.contributions import (
    ExtensionContributionError,
    ExtensionScheduledJobContribution,
    extension_contribution_registry,
)
from framework.knowledge import system_kb_reindex_job
from framework.logging.enhanced_logger import get_logger
from framework.memory import maintenance_progress, sleep_time
from framework.memory.maintenance_progress import MaintenanceReconciliation
from framework.memory.sleep_time import sleep_time_enabled
from framework.oauth import flow_states as oauth_flow_states
from framework.services import goal_continuation_reconciliation
from framework.services.goal_service import GoalService
from framework.services.llm_request_snapshot_service import BLOB_REAP_SLACK
from framework.services.prompt_composition_service import handle_prompt_composition
from framework.services.runtime_scope_policy_snapshot_service import RuntimeScopePolicySnapshotService
from framework.workers.funder_recovery_worker import register_funder_handlers
from framework.workers.provider_cost_reconciliation import (
    JOB_TYPE as PROVIDER_COST_JOB_TYPE,
    configured_scopes,
    reconcile_daily_provider_costs,
)
from framework.workers.scheduled_job_worker import register_job_handler

logger = get_logger()

# Maximum conversations one sleep-time recovery tick may requeue. Selected rows hold a cursor behind the
# conversation's part-sequence counter, so this is a spend/concurrency ceiling far more than a scan budget.
SLEEP_TIME_RECOVERY_SCAN_LIMIT = 100
MAINTENANCE_RECONCILIATION_BATCH_LIMIT = 100
MAINTENANCE_RECONCILIATION_COMPLETION_LIMIT = 25

# Canonical per-tenant scheduled jobs. Seeded into each tenant's ``scheduled_jobs``
# table during tenant bootstrap (idempotent, one row per (tenant, job_type)).
# ``schedule`` is a standard 5-field cron expression evaluated in ``timezone``.
DEFAULT_SCHEDULED_JOBS: tuple[dict[str, Any], ...] = (
    {"job_type": "funder_reservation_recovery", "schedule": "* * * * *", "timezone": "UTC"},
    # Bounded oldest-first polling; each healthy funder is checked once/hour.
    # Checkpointed recovery resumes on the next minute, not the next hour.
    {"job_type": "funder_hourly_reconciliation", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "goal_reconciliation", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "usage_summary_daily", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "prompt_composition", "schedule": "* * * * *", "timezone": "UTC"},
    {"job_type": "system_kb_reindex", "schedule": "0 6 * * 0", "timezone": "UTC"},
    {"job_type": "sleep_time_memory_recovery", "schedule": "*/5 * * * *", "timezone": "UTC"},
    {"job_type": "llm_request_snapshot_reaper", "schedule": "30 3 * * *", "timezone": "UTC"},
    {"job_type": "agent_lab_trace_phase_reaper", "schedule": "45 3 * * *", "timezone": "UTC"},
    {"job_type": "runtime_scope_policy_snapshot_reaper", "schedule": "15 4 * * *", "timezone": "UTC"},
    {"job_type": "conversation_wake_budget_reaper", "schedule": "*/15 * * * *", "timezone": "UTC"},
    {"job_type": "wiki_page_version_reaper", "schedule": "30 4 * * *", "timezone": "UTC"},
    {"job_type": "oauth_flow_state_reaper", "schedule": "*/15 * * * *", "timezone": "UTC"},
    {"job_type": "sleep_time_maintenance_reconciliation", "schedule": "*/15 * * * *", "timezone": "UTC"},
    {"job_type": "scheduled_job_execution_reaper", "schedule": "0 5 * * *", "timezone": "UTC"},
    {"job_type": "slack_event_receipt_reaper", "schedule": "10 5 * * *", "timezone": "UTC"},
    {"job_type": "client_request_fence_reaper", "schedule": "20 5 * * *", "timezone": "UTC"},
)
# Built-in job types whose owning feature creates and schedules its own row; they are not seeded, and their names
# are reserved against extension jobs.
FEATURE_SCHEDULED_JOB_TYPES: frozenset[str] = frozenset({CONVERSATION_TOPICS_JOB_TYPE, PROVIDER_COST_JOB_TYPE})


def _extension_scheduled_jobs() -> tuple[ExtensionScheduledJobContribution, ...]:
    """Return validated extension jobs, rejecting ownership collisions."""
    builtin_job_types = {spec["job_type"] for spec in DEFAULT_SCHEDULED_JOBS} | FEATURE_SCHEDULED_JOB_TYPES
    extension_jobs = extension_contribution_registry.scheduled_jobs()
    conflicts = sorted(job.job_type for job in extension_jobs if job.job_type in builtin_job_types)
    if conflicts:
        raise ExtensionContributionError(f"extension scheduled jobs collide with built-in job types: {conflicts}")
    return extension_jobs


def get_scheduled_job_specs(tenant: str | None = None) -> tuple[dict[str, Any], ...]:
    """Return built-in and extension job specs in deterministic order."""
    billing_job = ()
    if tenant is not None and configured_scopes(tenant):
        billing_job = ({"job_type": PROVIDER_COST_JOB_TYPE, "schedule": "0 12 * * *", "timezone": "UTC"},)
    return (
        DEFAULT_SCHEDULED_JOBS
        + billing_job
        + tuple(
            {"job_type": job.job_type, "schedule": job.schedule, "timezone": job.timezone}
            for job in _extension_scheduled_jobs()
        )
    )


def _positive_int_config(config: dict[str, Any], key: str, default: int) -> int:
    """Read an optional positive integer from job config: ``default`` when the key is absent, else a positive int.

    ``bool`` is rejected even though it subclasses ``int``; other ``int`` subclasses are accepted.
    """
    value = config.get(key)
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{key} must be a positive integer, got {value!r}")
    return value


# Retention deletes run as many short transactions of at most ``reap_batch_size`` rows (DATA-7), so a backlog after
# an outage never holds locks or builds WAL in one statement. A run stops after ``reap_run_limit`` rows per table and
# the next scheduled run continues; orphan sweeps only ever see rows a finished batch already unreferenced. Both are
# optional job-config keys.
_REAP_BATCH_SIZE = 1000
_REAP_RUN_LIMIT = 100_000


async def _reap(statement: TextClause, params: dict[str, Any], config: dict[str, Any]) -> ReapResult:
    """Run ``statement`` (a ``LIMIT :limit ... SKIP LOCKED`` delete) in bounded batches, one transaction each."""

    async def delete_batch(limit: int) -> int:
        async with tenant_write_scope(None) as session:
            return affected_rows(await session.execute(statement, {**params, "limit": limit}))

    return await reap_in_batches(
        delete_batch,
        batch_size=_positive_int_config(config, "reap_batch_size", _REAP_BATCH_SIZE),
        run_limit=_positive_int_config(config, "reap_run_limit", _REAP_RUN_LIMIT),
    )


_EXPIRED_LLM_REQUEST_SNAPSHOTS = skip_locked_claim(
    "WITH expired AS ("
    "SELECT usage_event_key FROM llm_request_snapshots "
    "WHERE created_at < now() - (:days * interval '1 day') "
    "ORDER BY created_at, usage_event_key LIMIT :limit FOR UPDATE SKIP LOCKED"
    ") DELETE FROM llm_request_snapshots s USING expired e WHERE s.usage_event_key = e.usage_event_key"
)
# A blob is deleted once it has not been referenced for the retention window plus ``BLOB_REAP_SLACK`` and no
# surviving snapshot references it. The age bound walks ``llm_request_blobs_last_referenced_idx`` oldest first, so a
# batch reads only blobs old enough to be orphans; each reference column has its own index probe: the system and
# tool lists and the whole provider request of every row, the whole message array of a row without a manifest, and
# the manifest pieces through the GIN index on ``blob_hashes``.
_ORPHAN_LLM_REQUEST_BLOBS = skip_locked_claim(
    "WITH orphan AS ("
    "SELECT b.hash FROM llm_request_blobs b "
    "WHERE b.last_referenced_at < now() - (:days * interval '1 day') - (:slack_seconds * interval '1 second') "
    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.system_hash = b.hash) "
    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.tools_hash = b.hash) "
    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.provider_request_hash = b.hash) "
    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s "
    "WHERE s.messages_hash = b.hash AND s.request_manifest IS NULL) "
    "AND NOT EXISTS (SELECT 1 FROM llm_request_snapshots s WHERE s.blob_hashes @> ARRAY[b.hash]) "
    "ORDER BY b.last_referenced_at LIMIT :limit FOR UPDATE OF b SKIP LOCKED"
    ") DELETE FROM llm_request_blobs b USING orphan o WHERE b.hash = o.hash"
)


async def handle_llm_request_snapshot_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete request snapshots past the retention window, then sweep orphan blobs.

    Snapshots age out first. A blob is content-addressed and shared across many snapshots; it is removed only once
    it has gone unreferenced past the retention window plus ``BLOB_REAP_SLACK`` and no surviving snapshot references
    it through any reference column (see ``_ORPHAN_LLM_REQUEST_BLOBS``). The age bound also keeps a blob that a
    capture is reusing, or that awaits the snapshot row a queued outbox intent will write, out of the sweep. A blob
    orphaned by a run that stops early is swept by the next.
    """
    retention_days = _positive_int_config(config, "retention_days", LLM_REQUEST_SNAPSHOT_RETENTION_DAYS)
    logger.info(f"Running llm_request_snapshot_reaper for tenant {tenant_id} (retention {retention_days}d)")

    snapshots = await _reap(_EXPIRED_LLM_REQUEST_SNAPSHOTS, {"days": retention_days}, config)
    blobs = await _reap(
        _ORPHAN_LLM_REQUEST_BLOBS,
        {"days": retention_days, "slack_seconds": BLOB_REAP_SLACK.total_seconds()},
        config,
    )
    backlog_may_remain = snapshots.backlog_may_remain or blobs.backlog_may_remain

    logger.info(
        f"llm_request_snapshot_reaper deleted {snapshots.deleted} snapshot(s) and "
        f"{blobs.deleted} orphan blob(s) for tenant {tenant_id}; backlog_may_remain={backlog_may_remain}"
    )
    return {
        "deleted_snapshots": snapshots.deleted,
        "deleted_blobs": blobs.deleted,
        "backlog_may_remain": backlog_may_remain,
    }


_EXPIRED_TRACE_PHASE_PARTS = skip_locked_claim(
    "WITH expired AS ("
    "SELECT id FROM conversation_parts "
    "WHERE part_type IN ('phase_request', 'phase_response') "
    "AND started_at < now() - (:days * interval '1 day') "
    "ORDER BY started_at, id LIMIT :limit FOR UPDATE SKIP LOCKED"
    ") DELETE FROM conversation_parts cp USING expired e WHERE cp.id = e.id"
)
_ORPHAN_TRACE_PHASE_PAYLOADS = skip_locked_claim(
    "WITH orphan AS ("
    "SELECT p.part_id FROM agent_lab_trace_phase_payloads p "
    "WHERE NOT EXISTS (SELECT 1 FROM conversation_parts cp WHERE cp.id = p.part_id) "
    "LIMIT :limit FOR UPDATE OF p SKIP LOCKED"
    ") DELETE FROM agent_lab_trace_phase_payloads p USING orphan o WHERE p.part_id = o.part_id",
    any_order=True,
)
_ORPHAN_TRACE_PHASE_BLOBS = skip_locked_claim(
    "WITH orphan AS ("
    "SELECT b.hash FROM agent_lab_trace_phase_blobs b "
    "WHERE NOT EXISTS (SELECT 1 FROM agent_lab_trace_phase_payloads p WHERE p.content_hash = b.hash) "
    "LIMIT :limit FOR UPDATE OF b SKIP LOCKED"
    ") DELETE FROM agent_lab_trace_phase_blobs b USING orphan o WHERE b.hash = o.hash",
    any_order=True,
)


async def handle_agent_lab_trace_phase_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete retained trace phase rows, then sweep orphan payload blobs.

    The part-type predicate keeps pruning away from visible timeline rows. No
    conversation-scoping predicate is needed: ``phase_request`` / ``phase_response``
    rows are persisted only when ``persist_trace_phases`` is set — that is, for
    turns whose request opted into ``debug`` (see the chat / direct-run handlers).
    Retention is those rows' single lifecycle clock, so unfiltered pruning by
    ``started_at`` only ever touches debug phase rows.
    """
    retention_days = _positive_int_config(config, "retention_days", AGENT_LAB_TRACE_PHASE_RETENTION_DAYS)
    logger.info(f"Running agent_lab_trace_phase_reaper for tenant {tenant_id} (retention {retention_days}d)")

    parts = await _reap(_EXPIRED_TRACE_PHASE_PARTS, {"days": retention_days}, config)
    payloads = await _reap(_ORPHAN_TRACE_PHASE_PAYLOADS, {}, config)
    blobs = await _reap(_ORPHAN_TRACE_PHASE_BLOBS, {}, config)
    backlog_may_remain = parts.backlog_may_remain or payloads.backlog_may_remain or blobs.backlog_may_remain

    logger.info(
        f"agent_lab_trace_phase_reaper deleted {parts.deleted} phase part(s), "
        f"{payloads.deleted} orphan payload link(s), and {blobs.deleted} orphan blob(s) "
        f"for tenant {tenant_id}; backlog_may_remain={backlog_may_remain}"
    )
    return {
        "deleted_parts": parts.deleted,
        "deleted_orphan_payloads": payloads.deleted,
        "deleted_blobs": blobs.deleted,
        "backlog_may_remain": backlog_may_remain,
    }


async def handle_runtime_scope_policy_snapshot_reaper(tenant_id: str, _config: dict[str, Any]) -> dict[str, int | bool]:
    """Prune several bounded transactions and signal when the run ceiling may leave backlog."""
    service = RuntimeScopePolicySnapshotService()

    async def delete_batch(limit: int) -> int:
        return await service.cleanup_expired(tenant_name=tenant_id, limit=limit)

    result = await reap_in_batches(
        delete_batch,
        batch_size=RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE,
        run_limit=RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT,
    )
    deleted_total, batches, backlog_may_remain = result.deleted, result.batches, result.backlog_may_remain

    logger.info(
        f"runtime_scope_policy_snapshot_reaper deleted {deleted_total} snapshot(s) "
        f"in {batches} batch(es) for tenant {tenant_id}; backlog_may_remain={backlog_may_remain}"
    )
    return {
        "deleted_snapshots": deleted_total,
        "batches": batches,
        "backlog_may_remain": backlog_may_remain,
    }


async def handle_conversation_wake_budget_reaper(_tenant_id: str, _config: dict[str, Any]) -> dict[str, int]:
    """Remove expired fan-out counters without blocking active publishers. A job handler: owns its transaction."""
    async with tenant_write_scope(None) as session:
        deleted = await session.execute(
            skip_locked_claim("""
            WITH expired AS (
                SELECT conversation_id,chain_id FROM conversation_wake_budgets
                WHERE expires_at<=statement_timestamp()
                ORDER BY expires_at LIMIT 10000 FOR UPDATE SKIP LOCKED
            )
            DELETE FROM conversation_wake_budgets b USING expired e
            WHERE (b.conversation_id,b.chain_id)=(e.conversation_id,e.chain_id)
        """)
        )
    return {"deleted_budgets": affected_rows(deleted)}


async def handle_wiki_page_version_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Purge personal wiki history and trash entries past the retention window."""
    retention_days = _positive_int_config(config, "retention_days", WIKI_PAGE_VERSION_RETENTION_DAYS)
    db = await get_database()
    deleted = await WikiStore(db).purge_expired_wiki_page_versions(retention_days=retention_days)
    logger.info(
        f"wiki_page_version_reaper deleted {deleted} version(s) for tenant {tenant_id}",
        event="wiki_page_version_reaper.completed",
        data={"tenant_id": tenant_id, "retention_days": retention_days, "deleted_versions": deleted},
    )
    return {"deleted_versions": deleted, "retention_days": retention_days}


# Operational journals (CQ-030, CQ-031). These deletes take any expired row rather than the oldest first: the tables
# have no index on their clock, and an unordered ``LIMIT`` stops scanning as soon as it has a batch.
_EXPIRED_SCHEDULED_JOB_EXECUTIONS = skip_locked_claim(
    "WITH latest_failure AS ("
    "SELECT DISTINCT ON (job_id) id FROM scheduled_job_executions "
    "WHERE status = 'failed' "
    "ORDER BY job_id, completed_at DESC NULLS LAST, id DESC"
    "), expired AS ("
    "SELECT x.id FROM scheduled_job_executions x "
    "WHERE x.status IN ('completed', 'failed') "
    "AND x.completed_at < now() - (:days * interval '1 day') "
    "AND x.id NOT IN (SELECT id FROM latest_failure) "
    "LIMIT :limit FOR UPDATE OF x SKIP LOCKED"
    ") DELETE FROM scheduled_job_executions x USING expired e WHERE x.id = e.id",
    any_order=True,
)


async def handle_scheduled_job_execution_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete finished scheduler execution rows past the window, keeping each job's latest failure.

    Only ``completed`` and ``failed`` rows go; ``queued``/``running`` rows belong to the stale-execution sweep. The
    execution key of a deleted row names an occurrence the scheduler will never claim again.
    """
    retention_days = _positive_int_config(config, "retention_days", SCHEDULED_JOB_EXECUTION_RETENTION_DAYS)
    executions = await _reap(_EXPIRED_SCHEDULED_JOB_EXECUTIONS, {"days": retention_days}, config)
    logger.info(
        f"scheduled_job_execution_reaper deleted {executions.deleted} execution(s) for tenant {tenant_id}; "
        f"backlog_may_remain={executions.backlog_may_remain}"
    )
    return {
        "deleted_executions": executions.deleted,
        "retention_days": retention_days,
        "backlog_may_remain": executions.backlog_may_remain,
    }


_EXPIRED_SLACK_EVENT_RECEIPTS = skip_locked_claim(
    "WITH expired AS ("
    "SELECT id FROM slack_event_receipts "
    "WHERE processing_status IN ('processed', 'failed', 'ignored') "
    "AND received_at < now() - (:days * interval '1 day') "
    "LIMIT :limit FOR UPDATE SKIP LOCKED"
    ") DELETE FROM slack_event_receipts r USING expired e WHERE r.id = e.id",
    any_order=True,
)


async def handle_slack_event_receipt_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete settled Slack event receipts (and their redacted payloads) past the window.

    A receipt only deduplicates Slack's redeliveries, which stop within hours. ``received``/``processing`` receipts
    are left alone: they are evidence of an interrupted delivery, not history.
    """
    retention_days = _positive_int_config(config, "retention_days", SLACK_EVENT_RECEIPT_RETENTION_DAYS)
    receipts = await _reap(_EXPIRED_SLACK_EVENT_RECEIPTS, {"days": retention_days}, config)
    logger.info(
        f"slack_event_receipt_reaper deleted {receipts.deleted} receipt(s) for tenant {tenant_id}; "
        f"backlog_may_remain={receipts.backlog_may_remain}"
    )
    return {
        "deleted_receipts": receipts.deleted,
        "retention_days": retention_days,
        "backlog_may_remain": receipts.backlog_may_remain,
    }


# An admission is closed once its producer drained or was recovered and, when its fence was stopped, the stop was
# confirmed. Age alone never closes one (see begin_client_request_execution), so an open admission and its fence stay.
_CLOSED_CLIENT_REQUEST_ADMISSIONS = skip_locked_claim(
    "WITH closed AS ("
    "SELECT a.id FROM client_request_execution_admissions a "
    "JOIN client_request_cancellation_fences f ON f.id = a.fence_id "
    "WHERE (a.drained_at IS NOT NULL OR a.producer_recovered_at IS NOT NULL) "
    "AND (f.stop_requested_at IS NULL OR a.stop_confirmed_at IS NOT NULL) "
    "AND GREATEST(a.created_at, a.drained_at, a.producer_recovered_at, a.stop_confirmed_at) "
    "< now() - (:days * interval '1 day') "
    "LIMIT :limit FOR UPDATE OF a SKIP LOCKED"
    ") DELETE FROM client_request_execution_admissions a USING closed c WHERE a.id = c.id",
    any_order=True,
)
_IDLE_CLIENT_REQUEST_FENCES = skip_locked_claim(
    "WITH idle AS ("
    "SELECT f.id FROM client_request_cancellation_fences f "
    "WHERE GREATEST(f.created_at, f.stop_requested_at) < now() - (:days * interval '1 day') "
    "AND NOT EXISTS (SELECT 1 FROM client_request_execution_admissions a WHERE a.fence_id = f.id) "
    "LIMIT :limit FOR UPDATE OF f SKIP LOCKED"
    ") DELETE FROM client_request_cancellation_fences f USING idle i WHERE f.id = i.id",
    any_order=True,
)


async def handle_client_request_fence_reaper(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete closed client-request admissions past the window, then fences with no admission left.

    The window is the replay window: a client that reuses a ``client_call_id`` after it gets a fresh fence that has
    not been stopped. Admission takes the fence row lock before inserting, so a fence being reused is skipped.
    """
    retention_days = _positive_int_config(config, "retention_days", CLIENT_REQUEST_FENCE_RETENTION_DAYS)
    params = {"days": retention_days}
    admissions = await _reap(_CLOSED_CLIENT_REQUEST_ADMISSIONS, params, config)
    fences = await _reap(_IDLE_CLIENT_REQUEST_FENCES, params, config)
    backlog_may_remain = admissions.backlog_may_remain or fences.backlog_may_remain
    logger.info(
        f"client_request_fence_reaper deleted {admissions.deleted} admission(s) and {fences.deleted} fence(s) "
        f"for tenant {tenant_id}; backlog_may_remain={backlog_may_remain}"
    )
    return {
        "deleted_admissions": admissions.deleted,
        "deleted_fences": fences.deleted,
        "retention_days": retention_days,
        "backlog_may_remain": backlog_may_remain,
    }


async def handle_oauth_flow_state_reaper(_tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Delete expired OAuth flow states (Slack, Slack user link, MCP, connections) in bounded batches."""
    result = await _reap(oauth_flow_states.DELETE_EXPIRED_BATCH, {}, config)
    return {"deleted_flow_states": result.deleted, "backlog_may_remain": result.backlog_may_remain}


async def handle_system_kb_reindex(tenant_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """Enqueue effectful system-KB work onto the durable batch worker."""
    force_rebuild = config.get("force_rebuild", False)
    if not isinstance(force_rebuild, bool):
        raise ValueError(f"force_rebuild must be a boolean, got {force_rebuild!r}")

    submission = await system_kb_reindex_job.enqueue_system_kb_reindex(tenant_id=tenant_id, force_rebuild=force_rebuild)
    logger.info(
        "System KB scheduled reindex queued",
        event="system_kb_reindex.queued",
        data={
            "tenant_id": tenant_id,
            "force_rebuild": force_rebuild,
            "batch_job_id": submission.job_id,
            "batch_job_status": submission.status,
            "deduplicated": submission.deduplicated,
        },
    )
    return {
        "batch_job_id": submission.job_id,
        "batch_job_status": submission.status,
        "deduplicated": submission.deduplicated,
    }


async def handle_sleep_time_memory_recovery(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Requeue settled conversations that still have unclaimed maintenance work.

    Selection is driven by durable progress: a conversation is offered only when it holds an enrolled row that
    ``claim_maintenance`` would still accept, so an un-enrolled or already-complete conversation cannot consume a
    scan slot, and a claimed operation is left to reconciliation rather than stolen. One statement per tick, capped
    at ``scan_limit`` rows regardless of tenant size.
    """

    if not config_settings.AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED or not sleep_time_enabled(tenant_id):
        return {"scheduled": 0}

    scan_limit = _positive_int_config(config, "scan_limit", SLEEP_TIME_RECOVERY_SCAN_LIMIT)
    pending = await maintenance_progress.select_pending_maintenance(
        settle_delay_seconds=sleep_time.CREATION_DELAY_SECONDS, limit=scan_limit
    )
    sleep_time.schedule_maintenance_recovery(tenant_id, pending)
    logger.info(
        f"sleep_time_memory_recovery scheduled {len(pending)} pending conversation(s) for tenant {tenant_id}",
        event="sleep_time.recovery_scan",
        data={"tenant_id": tenant_id, "scheduled": len(pending), "scan_limit": scan_limit},
    )
    return {"scheduled": len(pending)}


async def handle_sleep_time_maintenance_reconciliation(tenant_id: str, config: dict[str, Any]) -> dict[str, int]:
    """Resolve interrupted maintenance claims from recorded provider evidence.

    Independent of the sleep-time spend switches: it makes no provider call, it can only release a claim proven
    never to have dispatched, and it can only complete an interval whose provider call is shown to have settled.
    Gated by ``AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED``, which defaults to false.
    """

    if not config_settings.AGENTFLOW_SLEEP_TIME_RECONCILIATION_ENABLED:
        return MaintenanceReconciliation().to_result()
    report = await maintenance_progress.reconcile_maintenance_claims(
        tenant_id,
        batch_limit=_positive_int_config(config, "batch_limit", MAINTENANCE_RECONCILIATION_BATCH_LIMIT),
        completion_limit=_positive_int_config(config, "completion_limit", MAINTENANCE_RECONCILIATION_COMPLETION_LIMIT),
    )
    logger.info(
        "Sleep-time maintenance claim reconciliation completed",
        event="sleep_time.maintenance_reconciliation_completed",
        data={"tenant_id": tenant_id, **report.to_result()},
    )
    return report.to_result()


async def handle_goal_reconciliation(_tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    """Run one bounded sweep under the scheduler's tenant-scoped occurrence claim."""

    repaired = await GoalService.repair_legacy_goal_transition_events()
    result = await goal_continuation_reconciliation.reconcile_stale_goal_continuations()
    return {
        "scanned": result.scanned,
        "closed": result.closed,
        "reassessed": result.reassessed,
        "orphaned_waits": result.orphaned_waits,
        "overdue_deadlines": result.overdue_deadlines,
        "repaired_legacy_transitions": repaired,
    }


def register_all_handlers() -> None:
    """Register the built-in, funder and extension scheduled job handlers with the scheduled job worker."""

    extension_jobs = _extension_scheduled_jobs()
    register_job_handler(CONVERSATION_TOPICS_JOB_TYPE, run_conversation_topics)
    register_funder_handlers()
    register_job_handler(PROVIDER_COST_JOB_TYPE, reconcile_daily_provider_costs)
    register_job_handler("goal_reconciliation", handle_goal_reconciliation)
    register_job_handler("usage_summary_daily", handle_usage_summary_daily)
    register_job_handler("prompt_composition", handle_prompt_composition)
    register_job_handler("system_kb_reindex", handle_system_kb_reindex)
    register_job_handler("sleep_time_memory_recovery", handle_sleep_time_memory_recovery)
    register_job_handler("llm_request_snapshot_reaper", handle_llm_request_snapshot_reaper)
    register_job_handler("agent_lab_trace_phase_reaper", handle_agent_lab_trace_phase_reaper)
    register_job_handler("runtime_scope_policy_snapshot_reaper", handle_runtime_scope_policy_snapshot_reaper)
    register_job_handler("conversation_wake_budget_reaper", handle_conversation_wake_budget_reaper)
    register_job_handler("wiki_page_version_reaper", handle_wiki_page_version_reaper)
    register_job_handler("oauth_flow_state_reaper", handle_oauth_flow_state_reaper)
    register_job_handler("sleep_time_maintenance_reconciliation", handle_sleep_time_maintenance_reconciliation)
    register_job_handler("scheduled_job_execution_reaper", handle_scheduled_job_execution_reaper)
    register_job_handler("slack_event_receipt_reaper", handle_slack_event_receipt_reaper)
    register_job_handler("client_request_fence_reaper", handle_client_request_fence_reaper)
    for job in extension_jobs:
        register_job_handler(job.job_type, job.handler)
