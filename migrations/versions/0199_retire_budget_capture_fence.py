"""Retire the provider-extensible budget runtime and unfence legacy usage writes.

The provider-extensible budget subsystem is out of service. Enforcement is the
legacy monthly-cap path again (``check_and_reserve_tenant_capacity``), whose
plumbing stayed wired through the refactor.

Two things installed by 0195 must go, or the revert would break the very path it
restores:

1. ``capture_legacy_budget_write`` raises on any legacy usage insert once
   ``budget_schema_state`` reaches ``cutover_fenced`` or ``active``. A database
   with no usage at migration time is set to ``active`` immediately, so every
   newly provisioned tenant is fenced from creation -- it would reject the
   restored writer on its first request. Dropping the triggers removes the fence
   and the ``budget_legacy_capture`` write amplification together.

2. The five budget scheduled jobs were seeded into every tenant's
   ``scheduled_jobs`` table. Their handlers are no longer registered, so they are
   deactivated rather than dispatched to nothing every minute. Deactivation keeps
   their history and stays correct if a partial rollout is rolled back.

The budget tables themselves are left in place: they are unreferenced once the
runtime is retired, and dropping twenty tables of financial schema adds risk
without removing any.

Revision ID: 0199_retire_budget_capture_fence
Revises: 0198_backfill_budget_period_partitions
"""

import time

from alembic import op
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError

revision = "0199_retire_budget_capture_fence"
down_revision = "0198_backfill_budget_period_partitions"
branch_labels = None
depends_on = None
backward_compatible = False

RETIRED_JOB_TYPES = (
    "budget_period_partitions",
    "budget_schema_activation",
    "budget_usage_rollup",
    "budget_counter_reconciliation",
    "budget_redis_recovery",
)


_MAX_LOCK_ATTEMPTS = 15
_CAPTURE_TRIGGERS = (
    ("llm_usage_events", "llm_usage_events_budget_capture"),
    ("persistence_outbox", "persistence_outbox_budget_capture"),
)


def _drop_capture_triggers_without_queueing() -> None:
    """Drop both capture triggers, holding locks on neither while retrying.

    Locks live for the whole transaction, not the savepoint that took them, and
    Alembic wraps ``upgrade()`` in one transaction. Dropping the triggers in
    separate savepoints would therefore hold ACCESS EXCLUSIVE on
    ``llm_usage_events`` for every retry against ``persistence_outbox`` -- up to
    a minute and a half of exactly the lock queue that caused the incident.

    So both locks are taken with NOWAIT inside a single savepoint, and any
    failure rolls that savepoint back, releasing both before the backoff. Either
    the whole step succeeds in one uncontended window or it holds nothing.
    """

    connection = op.get_bind()
    for attempt in range(_MAX_LOCK_ATTEMPTS):
        try:
            with connection.begin_nested():
                for table, trigger in _CAPTURE_TRIGGERS:
                    connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
                    connection.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
            return
        except OperationalError as exc:
            if "lock" not in str(exc).lower():
                raise
            # The contending writers are short transactions, so a window in
            # which both tables are free arrives quickly once we stop queueing.
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(
        "Could not take an uncontended lock on llm_usage_events and persistence_outbox "
        f"after {_MAX_LOCK_ATTEMPTS} attempts. Retry when the tables are quieter; the "
        "legacy usage writer stays fenced on tenants marked active until this succeeds."
    )


def upgrade() -> None:

    # Deactivate rather than delete. The scheduler only dispatches active rows,
    # so this stops the retired jobs just as effectively, and it is safe in the
    # states a partial rollout can leave behind:
    #
    #   * run history and failure state are preserved for diagnosis;
    #   * the admin activation path refuses job types absent from the code
    #     catalog, so a deactivated row cannot be turned back on by hand;
    #
    # Note on rollback: tenant bootstrap seeds with ON CONFLICT DO NOTHING, so a
    # deactivated row stays deactivated if the previous release is redeployed.
    # That is not a reason to delete instead -- rolling back to the release this
    # migration exists to retire reinstates the outage regardless, because its
    # admission fails closed while ``budget_schema_state`` is not active.
    op.execute(
        sa.text(
            """
            UPDATE scheduled_jobs
            SET active = false, next_run_at = NULL, updated_at = now()
            WHERE job_type = ANY(CAST(:job_types AS text[]))
              AND active
            """
        ).bindparams(job_types=list(RETIRED_JOB_TYPES))
    )

    # Last, so the exclusive locks these take are released by the commit that
    # immediately follows. Any statement after them would hold ACCESS EXCLUSIVE
    # on both usage tables for its own duration -- the scheduler update above
    # can wait on a row lock, which would have done exactly that.
    _drop_capture_triggers_without_queueing()


def downgrade() -> None:
    raise RuntimeError(
        "0199_retire_budget_capture_fence is forward-only; restoring the fence would "
        "reject the legacy usage writes the restored enforcement path depends on"
    )
