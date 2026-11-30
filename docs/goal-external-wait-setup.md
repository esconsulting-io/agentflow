# Durable external goal wait setup

A qualifying workflow provider advertises `supports_durable_wait_setup = True` and implements both request-based start and cancellation. Start must resolve the same remote identity after terminal completion, not merely deduplicate active work. Cancellation must reserve that identity even before a delayed start arrives. A capability flag without these semantics is unsafe.

Core commits the continuation, all local timer branches, waiting checkpoint and `goal_wait_setup` batch job in one PostgreSQL transaction. No provider call occurs before commit. The job retains the exact accepted request, tenant, actor, funding and scope snapshots; it stores no bearer credential. The existing worker lifecycle provides renewable claims, cancellation and a bounded three-attempt failure policy. Provider RPCs hold no PostgreSQL session. Link persistence checks the current claim and locks the exact continuation so Stop or a winning timer cannot silently leave a newly linked active workflow.

A worker lost after remote acceptance replays only the qualifying request. If the continuation is already closed, it cancels by that same request, including when no handle was recorded. Exhausted or unsupported setup is retained as unknown and surfaces a blocked goal where still applicable; it does not replay through an older provider. Unknown acceptance can require operator reconciliation. A failed journal cannot be revived merely by repeating the original tool request.

## Syncly version 1

The paired Syncly provider sends `durableSetupVersion: 1` to the internal-only request and cancellation mutations. The API scopes deterministic journey and instance identities to the database tenant, goal, continuation, original idempotency key and actor. A stored request hash rejects changed input. The server-generated goal marker is validated before enabling terminal deduplication; ordinary MANUAL entry and older generated journeys keep their existing behavior.

The existing unique instance UUID is the concurrency fence. A canceled instance can serve as a pre-entry receipt; a delayed start returns that same terminal identity without enqueuing a start node. Existing active instances are canceled using the normal instance manager. General workflow execution, node idempotency and callback delivery retain their independent contracts.

## Activation and rollback

1. Deploy the additive API contract before enabling the new extension capability. Older request clients omit the version and retain their behavior.
2. Upgrade Core API and workers together before activating the qualifying extension. Older workers cannot process the new operation. The existing batch schema needs no migration.
3. Activate the versioned extension only against the qualified API. An older API rejects the unknown GraphQL input before acceptance; finite retries then expose failed setup rather than silently using a legacy request.
4. On rollback, retain the API's versioned identity and cancellation support and a capable worker until outstanding setup jobs are drained or inspected. Removing provider capability does not authorize legacy replay. Retain both job and remote receipt evidence.

Historical unlinked continuations without a setup journal cannot be inferred safe to resume. Existing linked waits retain their recorded identity. This protocol does not reconstruct a missing historical remote receipt or assert exactly-once arbitrary external side effects.

## Local qualification

`tests/integration/test_goal_durable_wait_setup.py` uses disposable PostgreSQL/Redis and the actual Syncly extension, GraphQL SDL/resolvers, generated workflow compiler/publication and MySQL models/migrations in an isolated API checkout. Explicit `AGENTFLOW_GOAL_API_WORKTREE`, `AGENTFLOW_GOAL_EXTENSION_WORKTREE`, `AGENTFLOW_GOAL_MYSQL_PORT`, `AGENTFLOW_GOAL_MYSQL_CONTAINER` and `AGENTFLOW_GOAL_NODE_BINARY` select that local composition. The API fixture owns its database and cleans it up. Its queue and callbacks are inert sinks; these checks do not qualify downstream node execution, Auth0 or a hosted installation.

Named cases protect lost acceptance across worker/Redis/API restart, delayed duplicates after Stop, timer-versus-arming races, all-or-nothing local setup and refusal to replay unknown acceptance after provider downgrade. The request path creates one setup job per accepted wait and one timer job per configured timed branch. Successful setup makes one remote start call; a cancellation race can add one request-based cancellation. Replays use the same identities, not additional workflow instances. No SQL transaction spans either RPC.
