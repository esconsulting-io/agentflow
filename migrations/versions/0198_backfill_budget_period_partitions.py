"""Cover every historical usage month with budget period partitions.

0195 created the partitioned budget and rollup tables with no default partition
and seeded only the current and next month.  The activation backfill replays the
whole legacy ``llm_usage_events`` table into ``usage_rollup_events`` and
``usage_daily_rollups``, keyed by the event's own ``usage_day``.  On any database
with usage older than the migration month the very first backfill batch raises
``no partition of relation "usage_rollup_events" found for row`` and rolls back,
so activation never leaves ``backfilling`` and canonical admission never becomes
active -- which fails every provider call closed.

Create the missing months up front so an already-migrated database recovers on
deploy rather than waiting for the on-demand path in
``framework.budget.partitions``.

Also index the live-grant probe used by the idle-capacity sweep, which was
hitting the statement timeout for the same reason: no index carried
``counter_key``.

Revision ID: 0198_backfill_budget_period_partitions
Revises: 0197_opaque_runtime_session_generations
"""

revision = "0198_backfill_budget_period_partitions"
down_revision = "0197_opaque_runtime_session_generations"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    """Intentionally does nothing. The work this migration existed for is retired.

    This originally created monthly partitions for every historical usage month
    and two indexes for the idle-capacity sweep. 0199 retires the canonical
    budget runtime, and after it nothing reachable writes to any partitioned
    budget table -- the only callers of the rollup writer are the retired
    activation backfill and the retired rollup job.

    Leaving the DDL in place would run ``CREATE TABLE ... PARTITION OF`` and
    ``CREATE INDEX`` against six partitioned parents, each taking ACCESS
    EXCLUSIVE while live writers hold them. On a staging database that took 171 seconds
    for one tenant -- against 14 seconds for the entire preceding six-migration
    chain -- and contributed to the database exhausting memory and restarting
    mid-deployment.

    So this becomes a no-op rather than being deleted: the revision stays in the
    lineage for databases already stamped with it, and the remaining migration
    work for every un-migrated tenant is 0199 alone, which takes brief locks.

    Empty partitions and indexes created by the original version on any database
    that already ran it are harmless and are left alone.
    """


def downgrade() -> None:
    # Dropping partitions would delete rollup rows.  The upgrade only adds empty
    # partitions, so leaving them in place is the safe inverse.
    pass
