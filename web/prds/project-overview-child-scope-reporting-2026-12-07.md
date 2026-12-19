# Child-scope reporting and conversation sources

## Goal

Give admins working in a parent scope two ways to understand activity across its hierarchy. Cost and Usage show a table of child scopes, with a drawer for inspecting each child. Explorer shows the recorded source scope on each conversation row so an admin can tell where a conversation started before opening it.

This draft uses **child scope** for a product, division, team, or equivalent node within the selected tenant. The same patterns apply when a nested scope has children of its own. The app treats independently selected tenants as separate access boundaries. Including those tenants in a single parent report would require a separate product and data-access decision.

## Two reusable patterns

| Pattern | When it appears | What the user can do |
| --- | --- | --- |
| **Compare child scopes and open details** | The selected reporting scope has direct children the admin can report on. Start on Cost Overview and Usage Overview. | Compare immediate children in one table. Activate a row to open a read-only drawer for that child. The parent report stays visible and retains its selected scope, date range, sort, and scroll position. |
| **Show the source of each record** | A collection can contain records from child scopes. Start with Agent Lab → Explorer whenever the selected scope has children. | Read **Source scope** on each conversation row and use the existing row action to open the conversation. Show the recorded origin, including a deeper descendant when applicable. A leaf view omits the redundant column. |

## Cost and Usage

- Show one row per reportable **direct child**, including children with a verified zero. Each row represents activity attributed to that child and its descendants. For example, the parent shows **Support** once with its team activity included. Teams appear individually when **Support** is the selected scope.
- Keep the authorized parent total visible. When the report supplies the categories, show **Direct to [parent]** and **Unattributed** separately from child rows. If coverage is incomplete, identify it instead of deriving a residual or filling missing values with zeros. Label a parent total that covers more activity than the displayed child breakdown. Apply the same coverage and time boundaries to comparisons.
- **Cost** shows child scope, spend over the selected range, and the effective monthly budget or funding source where available. The drawer shows the child’s spend trend, month-to-date budget use, and funding details. Label the spending and budget periods independently. Identify inherited caps and shared pools by their source. Shared pool balances describe the pool and are never summed across child rows.
- **Usage** shows child scope, requests, conversations, and tokens for the selected range. The drawer shows the child’s request trend and those totals. Use authoritative rollups for counts that can overlap between scopes.
- The drawer header shows the child name and ancestry. The report controls the date range, including refreshes while the drawer is open. Closing the drawer returns focus to the originating row. A child read can show loading, retry, empty, or unavailable independently of the parent report. Changing the selected tenant or parent scope closes the drawer and clears its data.

## Conversation sources

- Show the most specific verified creation scope, with enough path context to distinguish same-named scopes. A conversation created directly in the selected parent shows that parent’s name, or **Tenant level** when it was created at the tenant root.
- If creation scope is unavailable or only the storage partition is known, show **Source scope unknown**. A known scope whose name cannot be safely resolved can use **Scope name unavailable**. The list and detail use the same attribution rules. Prefer the recorded path and names so a later move or rename does not change the displayed origin.
- Decide whether the column appears from the verified hierarchy, independent of the current page of results. Keep conversation selection, filters, and pagination as they work today. A source-scope filter is a follow-up if users need it.

## Proposed delivery order

| Step | Deliverable | Dependency |
| --- | --- | --- |
| **1. Verify hierarchy and report coverage** | Confirm which providers can return the authorized direct children for a report, correctly attributed spend and usage for an exact time window, and the applicable monthly budget and funding owner. Verify Explorer source attribution with real examples, including older records. | Existing scope directory, report data, and conversation list payloads. If a provider lacks reliable rollups, make the missing server/SDK contract a prerequisite for that report. Use a bounded batched read for the table and fetch the detailed report when a drawer opens. |
| **2. Ship the Cost table and drawer** | Establish the shared table and drawer interaction in Cost Overview. Reuse existing Cost display logic for spend and effective funding. Reconcile the existing Xplor account rollup with the new view so comparable data has one place in the report. | Step 1 for the enabled provider. |
| **3. Apply the same pattern to Usage** | Add the child table to Usage Overview. Reuse the Cost interaction and drawer shell with Usage-specific measures and detail. | Step 1 for Usage data and the interaction established in Cost. |
| **4. Add Explorer source attribution** | Add the conditional **Source scope** column and share its formatter with conversation detail. | Verification of hierarchy visibility and source attribution from step 1. This can ship independently of the report work. |

## Acceptance criteria

- In a tenant with two products and teams under one product, the tenant report includes one row per product. The product report includes one row per direct child. A leaf scope has no child table. Direct parent activity and any unattributed activity use separate categories where the report supports them.
- A child row opens the correct read-only drawer with click or keyboard activation. The drawer agrees with the parent row for the same metric and period. Closing it preserves the parent context and restores focus. The interaction works at desktop and mobile widths.
- A zero-activity child, unavailable metrics, a capped child, and two children drawing from the same pool are distinguishable. Changing the reporting range updates range-based figures without changing the meaning of monthly budget values. Shared funding never inflates the parent budget total.
- Explorer distinguishes records created in the parent, a child, a deeper descendant, and an unknown source across paginated results. It omits the source column in a leaf scope and continues to open the selected conversation normally.
- The server restricts rows and details to authorized data. Child IDs and displayed labels do not grant access. Requests verify the tenant, scope and report period, and a stale response cannot reappear after a scope change or loss of access.
- The implementation declares the tables, drawer modes, and Explorer column behavior in the route registry, regenerates the app map, and verifies both parent and leaf modes in browser QA and the repository’s UI review.

## Decisions to confirm

1. **Placement and first release.** The proposed entry points are Cost Overview, Usage Overview, and Agent Lab Explorer. The first drawer version is read-only. Budget edits continue through the existing Cost workflow.
2. **Scope and attribution.** The proposed reporting grain is one row per direct child, inclusive of that child’s descendants. Conversations show the most specific recorded origin. Independently selected tenants need an explicit decision before they enter either pattern.
3. **Provider rollout.** Enable each report where authoritative coverage is available. If the first provider lacks direct-child measurement or reliable budget ownership, schedule the missing data work before shipping that report.

## Current implementation references

- The scope directory already loads authorized options one level at a time. [Workspace scope directory](../src/lib/workspace-scope.ts#L80)
- Cost already renders an Xplor account portfolio using lineage and direct account attribution. This is a reuse candidate whose grouping needs to be checked against the proposed inclusive-child row. [Cost reporting](../src/lib/cost-reporting.ts#L4), [Account table](../src/components/cost/CostReporting.vue#L24)
- Usage currently fetches metrics for the selected workspace and returns model, tool, agent, and user breakdowns. A comparable direct-child report is unverified. [Usage read](../src/lib/sdk-usage-repository.ts#L111), [Usage metrics](../src/lib/usage.ts#L36)
- Explorer already maps recorded creation scope onto each row, and its detail panel distinguishes recorded, partition-only, and unknown sources. [Row mapping](../src/lib/admin-explorer.ts#L94), [Detail formatter](../src/components/lab/explorer/ExplorerReviewPanel.vue#L34)

## Standalone reporting prerequisite

The Standalone extension records limited scope lineage for its caching report. It does not register a reporting entitlement for the Cost and Usage endpoints. Core can return tenant-wide activity when a provider has no reporting entitlement. The app can list verified children in that situation and shows their figures as unavailable.

Populate Standalone child figures once the backend can attest to scoped coverage for spend, requests, conversations, and tokens. The contract needs to apply the verified child and its descendants to both usage events and conversation reads, distinguish older activity without scope attribution, and expose the resolved budget owner independently of report coverage. A product, division, and team fixture should compare child reports with the parent before the app enables those figures. [Standalone registration](https://github.com/esconsulting-io/honeycomb-agentflow-extensions/blob/main/standalone_agentflow/extension.py), [Core entitlement resolution](https://github.com/SynclyUS/agentflow/blob/main/framework/extensions/budget_context.py#L460)
