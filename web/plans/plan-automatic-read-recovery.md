# Recover failed reads automatically with a visible retry

This plan covers the 13 workspace access and selection surfaces and the related failed reads in the [AgentFlow inventory](/Users/andyswansburg/.codex/visualizations/2026/11/22/01a20097-5d94-78c2-9f7e-071d2a5faf4a/research/agentflow-manual-read-recovery.md). The scope comes from the user request.

## Backend

### API contract additions and changes

Reuse the existing runtime configuration, tenant directory, authorization, and feature read APIs. Core remains the authority for access, tenant identity, scope, and permissions. The app starts a fresh scoped SDK operation for each authorized read attempt and preserves the server's response semantics. Tenant access and several feature repositories currently configure zero SDK transport retries. Keep that setting and apply the new behavior only to the app's explicitly registered reads. [Verified workspace context](../adrs/require-verified-workspace-context.md) · [Scoped SDK](../src/lib/scoped-sdk.ts)

### Database migrations

The plan requires zero database migrations and introduces zero database writes.

### Workers and background processing

Recovery runs in the active browser view and requires zero changes to workers, queues, or server schedules.

## Frontend

### Frontend integration and reuse

#### Put recovery in the owner of each read

- Add a shared frontend controller for scheduling repeatable reads. The screen or existing read controller supplies the operation, request identity, and access requirements. It continues to own data, cache, drafts, and focus. Give the shared controller a single job across screens, covering failure classification, timing, lifecycle events, and cancellation. Reuse the app's existing abort and generation checks and Usage's existing request coalescing. [Independent read and mutation ownership](../adrs/confirm-mutations-in-the-original-context.md) · [Cost read controller](../src/lib/cost-requests.ts)
- Register specific operations the app can safely repeat, irrespective of HTTP method. Some scope resolutions are read-only operations even when their SDK transport uses a POST. Keep raw SDK errors or typed causes through the repository boundary so the controller can tell a network failure from revocation, a malformed response, or a context mismatch. Existing generic error branches need this distinction to choose the right recovery. [Scope directory](../src/lib/workspace-scope.ts)
- Bind each read to the current read owner, session, tenant, provider and scope where applicable, resource, and query or range. Before a session exists, bind startup reads to the current startup attempt. A changed owner or query cancels the previous read and its timers. Every result still passes the owner's existing authority and generation checks before it can update the screen. A sibling consumer using an existing shared cache retains its own cancellation lifetime. [Verified workspace context](../adrs/require-verified-workspace-context.md) · [Independent read ownership](../adrs/confirm-mutations-in-the-original-context.md)
- Keep access and data recovery independent. When a gate requires verified access, park its dependent reads during recovery. As soon as it succeeds, start the specific reads whose current targets still match. A list failure retries that list and leaves a usable workspace and unrelated reads alone. Cost summary, reporting, and budget recover independently. Tool settings saved before a list refresh failed remain saved. [Usage workspace](../src/components/usage/UsageWorkspace.vue) · [Cost read owners](../src/components/cost/CostOwner.vue)

#### Retry policy

| Outcome | Proposed behavior |
|---|---|
| Connection failure, read timeout, or a known temporary service response | After the first failure, try up to three additional times with jittered delays around 1, 3, and 8 seconds. Limit the burst to 30 seconds from the first failure, including request time. After that, a still-visible affected region can check once per minute until it recovers or a terminal result arrives. |
| Rate limit | Use the later of the normal retry time and the server's retry interval, when provided. Apply that delay across requests covered by the same limit. |
| Offline or hidden | Pause scheduled recovery. On reconnect, or when the document is visible again, resume eligible reads. Focus and visibility events close together count as one trigger. A scheduled read and a lifecycle event share the same running attempt. |
| Session expired or access denied | End the retry cycle. Offer **Sign in** for an expired session. Use the existing read-only or denied state for verified permissions, with a workspace switch or permission guidance where appropriate. |
| Invalid link, missing capability or record, invalid response, scope mismatch, or unclassified failure | End the retry cycle and present the relevant state. For an invalid link, offer workspace selection. Render an empty result only after a verified successful read. |

Use one in-flight request and one retry timer per read identity. Limit background retries to two simultaneous operations per API origin and give current navigation and user-initiated reads priority. Focus or reconnect can wake a paused check. Keep the attempt budget, backoff, and server delay across those events. **Try again** requests the next attempt for that same read and consumes a pending scheduled attempt if one exists. It can advance a local waiting period, subject to the shared concurrency limit and any server-imposed delay. Disable it while the read is running or cannot start. Routine revalidation of healthy screens retains its existing triggers.

#### Make the normal path self-recovering

- Keep the page title, current selection, filters, date range, and draft while an eligible read is recovering. Use the component's loading state on first load. During revalidation, keep previously verified data only when the owning screen already permits it for the same session, scope, and query. Identify stale data when it could be mistaken for a current result. Restrictions on protected data and write controls take effect immediately when verification fails. Restore actions only when Core verifies the current context.
- Give a brief transient failure one automatic attempt. If that attempt fails or cannot start promptly, show the error and a visible **Try again** button together in the affected region. Keep the error and button in place while another attempt is pending, and remove them when the read succeeds. Use the Acorn table or collection error state for a failed data read and an Acorn `InlineAlert` near the affected work for a workspace-wide blocker. Announce meaningful transitions once and keep focus stable. For a terminal problem, show the action that can resolve it, such as **Sign in** or **Choose workspace**. [Acorn ownership](../adrs/preserve-native-acorn-ownership.md) · [App recovery guidance](../.agents/skills/acorn-ui-product-design-extension/SKILL.md#refresh-and-recovery-actions)
- On workspace selection and linked routes, retry the specific failed tenant, provider, child options, or authorization read with the person's current choices intact. An empty authorized tenant list keeps its explicit no-access message. In Tools, pair **Couldn’t load tools** with **Try again**. When verification blocks the current operation, use **Couldn’t verify workspace access. Editing is paused.** with **Try again** in the workspace alert. Show the blocking access error first when the catalog depends on it. If both errors are independently actionable, use **Retry loading tools** and **Retry workspace access** so each action is clear on its own.
- Apply the same policy to ordinary catalog, detail, settings, report, draft hydration, and post-save refresh reads in the inventory. This includes read failures currently shown without a Retry button. At sign-in, retry an eligible runtime configuration read and an identifiable temporary failure during silent session restoration. Interactive sign-in, sign-out, and single-use Auth0 and MCP OAuth callbacks keep their existing entry points and replay protections. [App startup](../src/App.vue) · [Verified workspace context](../adrs/require-verified-workspace-context.md)
- Replace scattered read-retry controls with the contextual recovery action beside the affected state. An action that repeats a send, write, connection test, install, or reindex remains deliberate. Keep the separate **Check saved state** and edit-conflict flows. Their owners still use authoritative reads in the original context to confirm an uncertain outcome. [Mutation confirmation](../adrs/confirm-mutations-in-the-original-context.md)
- Verify the behavior with the existing browser fixtures. Cover an initial failure that recovers without a click, a sustained failure with a visible and usable **Try again**, and a manual click overlapping an automatic retry. Cover an already-open workspace, a prolonged outage, 401 and 403, a genuinely empty list, and a scope or range change during an in-flight read. Assert that recovery makes zero repeat writes, preserves draft and focus within the accepted context, and rejects results from retired owners. [Tools read fixture](../tests/browser/tools.spec.ts) · [Usage lifecycle fixture](../tests/browser/usage-up07.spec.ts) · [Mentions authority fixture](../tests/browser/mentions-sdk.spec.ts)

## Deployment and risks

Release the shared behavior first on Tools, MCPs, and Integrations, including both access and catalog failures. The same page puts the two recoveries side by side and can show whether the app keeps their scope clear. Extend it to the remaining workspace access surfaces once the pilot passes. Apply it to ordinary reads as their owners adopt typed failures and verify recovery independently. Roll back by removing the affected surface's adoption while other surfaces continue to use the shared controller.

Keep the existing Bugspray P1 rule `workflows/failed-load-is-not-shown-as-empty`. Exercise it with a sustained failure that shows a visible retry and remains distinct from a successful empty result. Add separate coverage for a temporary failure that recovers without a click. Update the relevant workflow definitions and browser tests to exercise both paths, including Tools catalogs and Usage metrics. [Shared Acorn workflows](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/main/context/product-design/workflows.md#design-reachable-states) · [Usage workflow catalog](../docs/workflows/usage-catalog.md#up06--recovery-and-measurement-semantics)
