# Goal scheduling clock

PostgreSQL is the authority for goal mutation timestamps, relative waits, deadline
admission, continuation reconciliation, attention reminders and the rolling daily
background-turn limit. `framework.database.clock.utc_now_naive` reads
`clock_timestamp() AT TIME ZONE 'UTC'`; database session timezones and application
clock skew do not change those decisions. Goal overview countdowns use an explicit
reference from that same clock.

Existing goal columns and naive JSON timestamps remain UTC-naive. Queue `run_after`
continues to use its existing aware UTC contract. Valid offset reminder timestamps
are compared as instants without rewriting their stored JSON. Workflow target-date
text is preserved; aware continuation expected/health timestamps are converted to
UTC before binding to naive columns. Deadline shape validation rejects aware input
as before; persistence checks whether the naive UTC deadline is still in the future.
The HTTP adapters retain a field-specific 422 for an elapsed deadline.

The clock read adds one bounded SQL query per mutation, reconciliation batch,
workflow invocation, budget check or positive overview. It uses the existing session
when available; independent reads use the canonical tenant session boundary. It adds
no per-criterion or per-continuation queries. A database failure propagates rather
than falling back to an application clock. No schema or stored-data rewrite is
required. Deployment and rollback are ordinary source changes; historical event and
trace timestamps remain intact.

`test_atomic_goal_timer_wait.py` has named PostgreSQL regressions for application
clocks one day fast and slow: relative timer/checkpoint timestamps, stale/deadline/
reminder due sets (including offset JSON), HTTP deadline/countdown behavior, and the
real rolling daily background limit. Replacing the clock reader with the application
clock makes the relative-wait regression fail by one day. Existing queue admission,
lease and atomic-wait receipts remain separate; this change does not alter their
state machines.
