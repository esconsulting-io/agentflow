# Interim parent-wake budgets

A child message reserves its per-child allowance and the conversation allowance in the same PostgreSQL transaction as
its transcript row and wake outbox intent. Rejection or failed publication rolls back both reservations. Redis availability
and process restarts do not change the allowance. The counter is local to the tenant database and references its exact
conversation; conversation deletion cascades the counter.

`CONVERSATION_WAKE_BUDGET` defaults to 60 successful publications. Each successful publication extends a sixteen-minute
idle deadline. Once that deadline passes, the next publication starts a fresh burst. Rejected messages do not extend it.
`INTERIM_WAKE_CONCURRENCY` defaults to eight execution permits per worker, taken after root admission. Both settings require
positive integers; invalid values fail explicitly.

Migration `0391_conversation_wake_budget` reconstructs the trailing active burst from the latest 60 eligible persisted
child-to-parent messages, stopping at the first gap greater than 960 seconds. Quiet conversations start without a counter.
For a deployment whose allowance exceeds 60, let old bursts expire before this bounded backfill or review a larger bound.
The migration retains transcript and accounting evidence.

Old Redis-only writers cannot share this authority. Drain interim-message publication and upgrade every writer before
resuming it; the migration is marked incompatible with old application workers. A coordinated rollback also drains this
work and retains the SQL counters. No deployment is authorized by this document.

Regression coverage uses the actual migrated transcript columns for populated backfill, verifies post-idle history and
sustained bursts, and exercises rollback, concurrent publishers and idle reset. The real background-child `message_parent`
journey verifies that aggregate refusal preserves the child's allowance and publishes no extra parent wake.
