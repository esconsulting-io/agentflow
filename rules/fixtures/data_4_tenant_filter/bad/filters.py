import sqlalchemy as sa

from agentflow_core.database.migration_models import BatchJob, ScheduledJob

JOBS = "SELECT id FROM scheduled_jobs WHERE tenant_id = :tenant_id AND active"  # expect: DATA-4/tenant-filter


def by_column(tenant: str):
    return sa.select(ScheduledJob).where(ScheduledJob.tenant_id == tenant)  # expect: DATA-4/tenant-filter


def by_table(table: sa.Table, tenant: str):
    return sa.delete(table).where(table.c.tenant_name == tenant)  # expect: DATA-4/tenant-filter


def by_metadata(tenant: str):
    metadata = BatchJob.job_metadata
    return sa.select(BatchJob.id).where(metadata["tenant_id"].astext == tenant)  # expect: DATA-4/tenant-filter


def by_keyword(query, tenant: str):
    return query.filter_by(tenant_id=tenant)  # expect: DATA-4/tenant-filter


JSON_FILTER = "SELECT id FROM batch_jobs WHERE id = :id AND metadata->>'tenant_id' = :tenant_id"  # expect: DATA-4/tenant-filter


def by_alias(until: str):
    # The alias is bound in one literal part of the f-string and filtered in another.
    return (
        f"SELECT f.id, f.request_id FROM client_request_cancellation_fences f WHERE f.created_at < {until} "  # expect: DATA-4/tenant-filter
        "AND f.tenant_id = :tenant"
    )
