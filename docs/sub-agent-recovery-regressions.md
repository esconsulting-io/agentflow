# Background sub-agent recovery

A child that exhausts its turn budget has unfinished work even if its forced wrap-up contains prose. The parent must receive `terminal_outcome=incomplete`, `truncated=true`, and the stop reason. Existing job/part status remains `failed`; the structured outcome distinguishes exhaustion from an ordinary execution error.

`message_sub_agent` can continue completed or incomplete attempts. It preserves the original result and queues one successor with saved scoped history, a fresh turn budget, and a new task ID. Subsequent messages use that ID. Cancelled attempts and ordinary failures are not restarted. Sending to a running attempt acknowledges persistence for its next turn boundary, not that the model has already read the message.

Continuation preserves the validated handoff arguments actually approved for execution. Follow-up text is a persisted parent-message injection consumed at the first turn boundary, including the caller's `continue_after_reply` choice. This supports custom schemas without adding a `message` field they may reject. Each new continuation resolves current agent approval settings with the initiating caller's explicit approval policy; the original queued job retains its dispatch-time approval snapshot.

Turn budgets belong to each execution. The default is 30; workflow `maxTurns` accepts 1–100. Migration 0231 changes existing 10-turn settings and the SQL default to 30, preserving other settings. Downgrade restores the SQL default without rewriting stored choices. Message-count quotas are removed; execution timeouts, concurrency, cancellation, and configured spending controls remain.

## Authoritative regressions

| Contract | Coverage | Harmful mutation |
|---|---|---|
| Partial and empty exhausted children cannot become successful background results | `test_max_turns_resilience.py`: real turn loop → Executable events → background consumer | Remove terminal metadata before Executable consumes it; both cases fail |
| Parent communication remains available past the old quota | `test_background_sub_agents.py`: 101 persisted parent messages | Reinstate the 12-message cutoff; test fails on message 13 |
| Finished attempts resume through the public tool; competing resumes create only one successor | `test_background_sub_agent_continuation.py`: real PostgreSQL, public `message_sub_agent`, completed/incomplete cases | Reject terminal attempts; both cases fail |
| History remains isolated and survives repeated continuations | Same PostgreSQL test, including another child's distinct content | Rebuild at conversation scope or discard inherited history |
| Request, delegated query, and job commit together | PostgreSQL write-failure test | Commit the job separately before the delegated-query write fails |
| Continuation reserves a disjoint sequence block and preserves display identity | Same PostgreSQL continuation test | Reserve only the request/query slots or omit request display metadata |
| Raised workflow limit reaches the outgoing request | `test_agent_request_response_format.py` | Restore the old 25-turn ceiling |
| Custom handoff schemas remain valid and follow-up text is deliverable independently | Same PostgreSQL continuation test, strict custom schema and real pending-message query | Rewrite the original arguments with `message`; approval validation rejects the successor |
| Continuations use current approval settings while preserving explicit caller overrides | `test_async_job_dispatch.py`: original job versus continuation, default/always/never policy | Reuse the old approval snapshot for continuations; three continuation cases fail |
| Background execution preserves explicit reasoning visibility | Same persisted dispatch test | Drop `include_reasoning=False` at worker dispatch; outgoing execution options differ |
| Ordinary failures and cancelled attempts cannot restart | Same PostgreSQL continuation test, empty terminal metadata and cancelled job | Remove the terminal-state guard; rejection cases enqueue forbidden successors |

The first three mutations were executed locally and failed for the intended reasons. The remaining mutations describe the failure each assertion protects; they are not claimed as executed mutation tests.

The additional mutations from the second audit (custom arguments, stale approval, reasoning visibility, and terminal-state rejection) were also executed and failed for the intended reasons. Existing parent-message turn-loop tests remain authoritative for consuming pending injections; the PostgreSQL test proves that continuation writes the discoverable message atomically, without duplicating those loop tests.

The third audit strengthens existing flows for three additional failures:

- Reply waiting must not miss a reply committed concurrently with job completion. The scoped round-trip test finishes the child during the status read; moving that read after the transcript read makes it report no reply.
- Approved argument edits must survive continuation. The PostgreSQL test responds through the approval manager, checks the persisted handoff before child execution, and verifies that the successor uses the approved arguments. Removing the request update restores the rejected input and fails the test. The worker also reapplies explicit saved model controls when no approval is required; retaining stale queued options fails the background dispatch test.
- Progress reads must expose persisted incomplete metadata and continuation guidance, while ordinary failures remain failures. The same PostgreSQL test exercises the public progress tool. Dropping the metadata from that tool loses the recovery signal and fails the test.

All four third-audit negative controls (reply race, approved-input persistence, saved execution controls, and progress metadata) were executed and failed for the intended reasons; the unmodified focused suites pass.

## Test and implementation cleanup

- Deleted the obsolete quota-counter test module and quota-rejection cases. The long exchange tests delivery instead of validating retired counter internals.
- Deleted the isolated reply-matcher test; the persisted round-trip test already proves that interim child messages are skipped.
- Retained distinct cancellation, concurrent-wake, authorization, and reply-delivery tests; these protect different production failures.
- Removed the production runner fallback for test doubles. Test doubles now implement the actual sub-agent adapter contract.
- Continuation reuses the persisted request's arguments instead of reparsing a second copy in job metadata.
- One terminal-detail field list owns event/result/persistence propagation.
- Fixed the scoped-history fixture's changing timestamp while retaining its exact history comparison.

## Verification boundaries

Live six-child Luna xhigh relays exercise background workers, parent wakeups, interleaved replies, exhaustion, and explicit continuation on isolated PostgreSQL/Redis. Browser proof uses a local harness that starts the real runtime and displays persisted attempts; it is not a Syncly SPA or hosted deployment test. No production data or infrastructure is changed.

The full local selector passed all integration tests. A pre-existing KB cleanup fixture makes one unit test connect to nonexistent `tenant-a` when unit tests inherit integration database variables; it reproduces on main and passes in the normal database-free unit shard. Keep hosted CI results separate from local proof.
