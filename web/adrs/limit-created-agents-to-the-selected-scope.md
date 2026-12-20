# Set up agent availability from the selected root

P07 in `src/lib/agents/scenes/p07.ts` allows creation at a resolved root or child. P01 supplies tenant permission and later scenes such as P16 can still deny creation to viewers. The agent exists before P07 starts. Until the first binding is confirmed, it may still be available throughout the tenant and impossible to edit from the selected scope.

## Write order and recovery

Each call to `setUpCreatedScope` in `src/lib/agents/create.ts` sends one `admin.scopes.upsert_resource_binding` request. Tenant creation needs no bindings. Root creation needs only the enable step.

1. Below a root, `p07.suppress-root` writes a remove binding at the first path segment to stop sibling scopes inheriting the agent. Other roots retain the tenant baseline. This binding already records the creation scope. The policy in `sdk-context.ts` therefore permits editing there even if the second write fails.
2. `p07.enable-scope` adds the agent at the selected scope and records it as created there. If only the first step succeeded, the agent remains unavailable under that root. Its Available switch can enable it at the creation scope.

Propagate a definite refusal. Treat a write without a definite answer as `WriteUnconfirmedError`. Before retrying, use `createdScopeSetup` to read the effective configuration and check which bindings were saved. Never repeat creation to recover a binding. If the user leaves without any binding, the app has no later way to finish recording ownership. `unfinishedSetupEffect` describes both possible outcomes while a write remains uncertain.
