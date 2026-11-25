"""Coordinate first user-projection publication with tenant-month evidence writers."""

from alembic import op

revision = "0273_user_projection_first_use"
down_revision = "0272_budget_cap_intent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE OR REPLACE FUNCTION lock_user_projection_first_use(tenant TEXT, period DATE, exclusive BOOLEAN)
        RETURNS void LANGUAGE plpgsql AS $fn$
        DECLARE lock_key BIGINT;
        BEGIN
            lock_key := hashtextextended('user-projection-first-use:' || tenant || ':' ||
                to_char(period, 'YYYY-MM-DD'), 0);
            IF exclusive THEN PERFORM pg_advisory_xact_lock(lock_key);
            ELSE PERFORM pg_advisory_xact_lock_shared(lock_key); END IF;
        END; $fn$;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION lock_funder_first_use(
            tenant TEXT, subject TEXT, period DATE, exclusive BOOLEAN
        ) RETURNS void LANGUAGE plpgsql AS $fn$
        DECLARE lock_key BIGINT;
        BEGIN
            PERFORM lock_user_projection_first_use(tenant, period, false);
            lock_key := hashtextextended('funder-first-use:' || tenant || ':' ||
                coalesce(subject, 'unscoped') || ':' || to_char(period, 'YYYY-MM-DD'), 0);
            IF exclusive THEN PERFORM pg_advisory_xact_lock(lock_key);
            ELSE PERFORM pg_advisory_xact_lock_shared(lock_key); END IF;
        END; $fn$;
    """)


def downgrade() -> None:
    # Preserve the additive writer barrier when application code rolls back.
    pass
