"""Retired budget workers must stay out of the schedule."""

from agentflow_core.workers import scheduled_job_catalog, scheduled_job_handlers as handlers

RETIRED_JOB_TYPES = frozenset(
    {
        "budget_period_partitions",
        "budget_schema_activation",
        "budget_usage_rollup",
        "budget_counter_reconciliation",
        "budget_redis_recovery",
    }
)


def test_no_budget_job_is_scheduled_or_registered() -> None:
    """Leaving these seeded would keep the retired subsystem running hourly."""

    from agentflow_core.workers import scheduled_job_worker

    seeded = {spec["job_type"] for spec in scheduled_job_catalog.get_scheduled_job_specs()}
    assert seeded & RETIRED_JOB_TYPES == set()

    scheduled_job_worker.job_handlers.clear()
    handlers.register_all_handlers()
    assert set(scheduled_job_worker.job_handlers) & RETIRED_JOB_TYPES == set()
