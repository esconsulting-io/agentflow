# Durable goal transitions

A goal mutation commits its model-facing `goal_transition` transcript event in the same PostgreSQL transaction as its state, criteria, continuation and goal-event changes. Rendering or transcript persistence failures roll back the mutation. The canonical event builder and existing fenced system-event upsert own content, sequence allocation and replay/activity projection. Stream notifications happen after commit.

Unchanged rendered state produces no duplicate history entry. `goal_runs.transition_event_part_id` points to the existing event with that exact state digest. A foreign key proves the part still exists; deleting the part clears the pointer. Every appended goal event invalidates the pointer, and the current mutation certifies it only after the transcript write succeeds. Certified event content cannot be overwritten by a delayed legacy writer.

## Existing goals and mixed workers

Migration `0392_atomic_goal_transition` adds nullable bookkeeping and leaves existing goal and transcript bytes unchanged. A goal with no certified pointer is repaired under its goal-row lock from a fresh snapshot and its latest durable goal event. Concurrent repairs produce one event. The minute `goal_reconciliation` scheduled job repairs at most 25 uncertified goals before its ordinary stale-wait sweep, including terminal and archived goals. An active legacy goal can also repair on entry to goal mode. Certified goal turns perform no extra history read.

Repair can recover the **current snapshot** when an older post-commit transcript write was lost. It cannot reconstruct intermediate historical snapshots that were never persisted. Missing goal-event evidence fails repair rather than inventing a transition.

Older workers can run against the additive schema: their appended goal events clear the certificate, and a current worker can repair the resulting legacy gap. Their state changes still use their original post-commit write protocol. The atomic state/event guarantee therefore requires all goal writers to use the new runtime. A delayed old write cannot overwrite an already certified event. The new scheduled-job type is ignored by an old scheduler that has no handler for it; a current scheduler must be running for automatic repair. Existing tenant bootstrap seeds the job idempotently and preserves admin scheduling choices.

Roll out the migration before the runtime. Runtime rollback may keep the additive migration; old workers retain their legacy recovery behavior. To downgrade the migration, first stop current writers and schedulers that require its pointer column. No hosted activation or fleet qualification is implied by local checks.

## Regression evidence

`tests/integration/test_goal_transition_atomicity.py` exercises failure after the actual transcript insert (all state and parts roll back), successful state/event ordering and exact version, overwrite refusal, old-writer invalidation, populated preceding-schema upgrade with a terminal goal, concurrent repair and repeated repair without duplicates. The scheduled-job claiming test exercises two concurrent polls and persisted success/failure results. Unit goal-service tests retain mutation and rendering coverage; a certified goal skips repair.
