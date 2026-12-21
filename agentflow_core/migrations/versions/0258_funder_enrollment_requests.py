"""Retain trusted funding paths for bounded asynchronous enrollment."""

from alembic import op

revision = "0258_funder_enrollment_requests"
down_revision = "0257_kb_historical_exposure_merge"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS funder_enrollment_requests (
            tenant_name TEXT NOT NULL,
            subject_key TEXT NOT NULL CHECK(subject_key ~ '^[0-9a-f]{64}$'),
            period_start DATE NOT NULL CHECK(extract(day FROM period_start)=1),
            environment TEXT NOT NULL,
            context JSONB NOT NULL CHECK(jsonb_typeof(context)='object' AND octet_length(context::text)<=32768),
            next_run_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            lease_token UUID,
            lease_until TIMESTAMPTZ,
            last_error TEXT CHECK(length(last_error)<=512),
            PRIMARY KEY(tenant_name,subject_key,period_start),
            CHECK((lease_token IS NULL)=(lease_until IS NULL))
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS funder_enrollment_requests_due
            ON funder_enrollment_requests(tenant_name,environment,next_run_at,subject_key)
    """)


def downgrade() -> None:
    # Retain pending recovery intent on application rollback.
    pass
