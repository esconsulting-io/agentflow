"""Maintain month-to-date LLM spend as a ledger-transaction counter.

Revision ID: 0208_tenant_month_spend_counter
Revises: 0206_repair_retired_prompt_assignments
Create Date: 2026-08-23

The budget preflight asked ``llm_usage_events`` for a tenant-month SUM once per
LLM call, so its cost grew with the tenant's usage history.  ``tenant_month_spend``
turns that into a bounded read of one row per user active in the month, kept
exact by a trigger inside the same transaction as the ledger insert -- the
pattern ``0164_conversation_total_cost`` already uses for
``conversations.total_cost_usd``.

Measured on PostgreSQL 16.10 with 1,000 / 10,000 / 100,000 current-month ledger
rows plus an equal volume of prior-month history, 50 sequential reads per scale
after a warm-up: the ledger scan's p50 was 2.3 / 11.1 / 38.9 ms while the
counter read held at 1.5 / 1.5 / 1.2 ms.  The scan grows with the tenant's
history; the counter is flat in it.  That flatness, not the absolute
millisecond, is why the counter exists -- the read sits in front of every LLM
call, so its cost must not track the ledger.

Double-counting safety.  The ledger writer inserts with
``ON CONFLICT (usage_event_key) DO NOTHING`` so a retried outbox apply is a
no-op.  ``AFTER INSERT ... FOR EACH ROW`` fires only for rows the statement
actually inserted, so a conflict-suppressed duplicate increments nothing.

Ordering.  ``CREATE TRIGGER`` takes a ``SHARE ROW EXCLUSIVE`` lock on
``llm_usage_events``, which conflicts with the ``ROW EXCLUSIVE`` lock every
``INSERT`` holds.  Creating the trigger before the backfill therefore:

* waits out every insert already in flight -- those rows are committed before
  the backfill's snapshot is taken, and their inserting backends planned against
  a catalog without the trigger, so they are counted by the backfill and not by
  the trigger;
* blocks every later insert until this migration commits -- so no row can slip
  in between the snapshot and the trigger becoming visible.

Staying counted once.  Counting a row correctly at INSERT only holds while the
columns that were counted stay put, so a ``BEFORE UPDATE`` guard refuses any
change to ``tenant_name``, ``created_at``, ``total_cost_usd``, ``user_id`` or
``principal_type``.  The budget activation backfill in
``framework/budget/activation.py`` only writes ``budget_*`` / ``attribution_*``
columns, so it is unaffected.

Each ledger row is therefore counted exactly once.  The backfill's
``ON CONFLICT ... DO UPDATE SET total_cost_usd = EXCLUDED.total_cost_usd``
assigns rather than accumulates, which is what makes a re-run idempotent: the
grouped SELECT is the complete truth for every key it emits, so restating it can
never double a total the way accumulation would.

Backfill scope.  Both readers -- the budget preflight and the admin enforcement
diagnostics -- ask only for the current month, so the backfill covers the
current month and the one before it rather than the ledger's whole history.  The
prior month is the margin for a deploy that straddles a month boundary.  Older
months are not lost data: ``llm_usage_events`` remains the ledger of record, and
a future reader that wants them can backfill them then, from a migration whose
cost is not paid while every insert is blocked.

Timeouts.  This transaction holds ``SHARE ROW EXCLUSIVE`` on
``llm_usage_events`` from ``CREATE TRIGGER`` until commit, so every insert waits
on it.  ``lock_timeout`` stops the migration queueing behind an unrelated
long-running transaction while holding nothing, and ``statement_timeout`` stops
a pathological backfill from blocking inserts indefinitely.  Either one aborts
the migration, which is the outcome to want: the usage write path is outboxed,
so inserts delayed by this transaction are retried rather than lost, but only if
the deploy fails fast instead of stalling.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0208_tenant_month_spend_counter"
down_revision = "0206_repair_retired_prompt_assignments"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # No house helper exists for these yet, so they are set inline. ``SET LOCAL``
    # scopes them to this migration's transaction and Alembic restores nothing
    # afterwards because the settings die with it.
    op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    op.execute(sa.text("SET LOCAL statement_timeout = '60s'"))

    # ``user_id`` is NOT NULL because it is part of the primary key, so ledger
    # rows with no attributed principal accumulate under the empty-string
    # bucket. A resolved principal id is never empty, so that bucket cannot
    # collide with a real user's row.
    #
    # ``principal_type`` is keyed alongside it because the admin enforcement
    # diagnostics break spend down by principal kind. Without it that endpoint
    # would need its own ledger scan, and month-to-date spend would have two
    # owners that can disagree.
    op.execute(
        sa.text(
            """
            CREATE TABLE tenant_month_spend (
                tenant_name TEXT NOT NULL,
                month DATE NOT NULL,
                user_id TEXT NOT NULL,
                principal_type TEXT NOT NULL,
                total_cost_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT tenant_month_spend_pkey PRIMARY KEY (tenant_name, month, user_id, principal_type),
                CONSTRAINT check_tenant_month_spend_month_is_first_of_month
                    CHECK (EXTRACT(DAY FROM month) = 1),
                CONSTRAINT check_tenant_month_spend_total_cost_non_negative
                    CHECK (total_cost_usd >= 0)
            )
            """
        )
    )

    # The month bucket is the UTC month of ``created_at``, matching the month
    # boundary the budget preflight computes in Python, so the counter cannot
    # drift with the server's TimeZone setting.
    op.execute(
        sa.text(
            """
            CREATE FUNCTION apply_tenant_month_spend()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                INSERT INTO tenant_month_spend (
                    tenant_name, month, user_id, principal_type, total_cost_usd, updated_at
                )
                VALUES (
                    NEW.tenant_name,
                    DATE_TRUNC('month', NEW.created_at AT TIME ZONE 'UTC')::date,
                    COALESCE(NEW.user_id, ''),
                    NEW.principal_type,
                    NEW.total_cost_usd,
                    NOW()
                )
                ON CONFLICT (tenant_name, month, user_id, principal_type) DO UPDATE
                SET total_cost_usd = tenant_month_spend.total_cost_usd + EXCLUDED.total_cost_usd,
                    updated_at = NOW();

                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER llm_usage_events_tenant_month_spend
            AFTER INSERT ON llm_usage_events
            FOR EACH ROW
            EXECUTE FUNCTION apply_tenant_month_spend();
            """
        )
    )

    # The counter is only correct while the columns it read at INSERT stay put.
    # An UPDATE to any of them would move the ledger without moving the counter,
    # and nothing would report the drift. There is deliberately no DELETE guard:
    # test fixtures legitimately clear the ledger, and a delete that skews the
    # counter is a visible test failure rather than silent production drift.
    op.execute(
        sa.text(
            """
            CREATE FUNCTION reject_tenant_month_spend_input_change()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                IF NEW.tenant_name IS DISTINCT FROM OLD.tenant_name
                   OR NEW.created_at IS DISTINCT FROM OLD.created_at
                   OR NEW.total_cost_usd IS DISTINCT FROM OLD.total_cost_usd
                   OR NEW.user_id IS DISTINCT FROM OLD.user_id
                   OR NEW.principal_type IS DISTINCT FROM OLD.principal_type
                THEN
                    RAISE EXCEPTION
                        'llm_usage_events row % is counted in tenant_month_spend; '
                        'tenant_name, created_at, total_cost_usd, user_id and principal_type are immutable',
                        OLD.id
                        USING ERRCODE = 'restrict_violation';
                END IF;

                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER llm_usage_events_counter_inputs_immutable
            BEFORE UPDATE ON llm_usage_events
            FOR EACH ROW
            EXECUTE FUNCTION reject_tenant_month_spend_input_change();
            """
        )
    )

    op.execute(
        sa.text(
            """
            INSERT INTO tenant_month_spend (
                tenant_name, month, user_id, principal_type, total_cost_usd, updated_at
            )
            SELECT
                tenant_name,
                DATE_TRUNC('month', created_at AT TIME ZONE 'UTC')::date,
                COALESCE(user_id, ''),
                principal_type,
                SUM(total_cost_usd),
                NOW()
            FROM llm_usage_events
            -- Round-tripped through 'UTC' in both directions so the bound is a
            -- timestamptz on the same UTC month boundary the bucket uses,
            -- rather than one the session's TimeZone would shift.
            WHERE created_at >= (
                (DATE_TRUNC('month', NOW() AT TIME ZONE 'UTC') - INTERVAL '1 month') AT TIME ZONE 'UTC'
            )
            GROUP BY 1, 2, 3, 4
            ON CONFLICT (tenant_name, month, user_id, principal_type) DO UPDATE
            SET total_cost_usd = EXCLUDED.total_cost_usd,
                updated_at = NOW()
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TRIGGER IF EXISTS llm_usage_events_counter_inputs_immutable ON llm_usage_events"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS reject_tenant_month_spend_input_change()"))
    op.execute(sa.text("DROP TRIGGER IF EXISTS llm_usage_events_tenant_month_spend ON llm_usage_events"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS apply_tenant_month_spend()"))
    op.execute(sa.text("DROP TABLE IF EXISTS tenant_month_spend"))
