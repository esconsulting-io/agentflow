"""Build the scheduled job catalog without starting handlers or workers."""

from __future__ import annotations

from typing import Any

from agentflow_core.config.settings import settings
from agentflow_core.conversation_topics import SCHEDULED_JOB_TYPE as CONVERSATION_TOPICS_JOB_TYPE
from agentflow_core.extensions.contributions import (
    ExtensionContributionError,
    ExtensionScheduledJobContribution,
    extension_contribution_registry,
)
from agentflow_core.workers.provider_cost_reconciliation import (
    JOB_TYPE as PROVIDER_COST_JOB_TYPE,
    configured_scopes,
)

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


FEATURE_SCHEDULED_JOB_TYPES: frozenset[str] = frozenset(
    {CONVERSATION_TOPICS_JOB_TYPE, PROVIDER_COST_JOB_TYPE, "decision_request_reaper"}
)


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
    inbox_job = ()
    if settings.DECISION_INBOX_ENABLED:
        inbox_job = ({"job_type": "decision_request_reaper", "schedule": "30 5 * * *", "timezone": "UTC"},)
    return (
        DEFAULT_SCHEDULED_JOBS
        + inbox_job
        + billing_job
        + tuple(
            {"job_type": job.job_type, "schedule": job.schedule, "timezone": job.timezone}
            for job in _extension_scheduled_jobs()
        )
    )
