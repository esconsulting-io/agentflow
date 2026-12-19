# Chat UI for AgentFlow Standalone App

Build a complete Chat experience in the existing [AgentFlow Standalone App](https://github.com/esconsulting-io/agentflow-standalone-app), using the Acorn timeline, agent and artifact UI developed in [Acorn PR #430](https://github.com/esconsulting-io/agentflow-ui-neutral/pull/430). The first delivery runs on explicit replay data. SDK wiring remains deferred.

Chat belongs in this application's existing Vue shell. Acorn remains the home of reusable components, composed blocks and demonstrated shared workflow behavior. The standalone app supplies navigation, conversation coordination and the replay host.

## Required experience

- Start a conversation and reopen a supplied conversation from the app's navigation.
- Compose a message and attachments with the public Acorn Composer, then replay sending, streaming, stopping, retrying and failure recovery.
- Read MainAgentTurn, ToolCall, AgentCall and their results using the shared owners already built. Opening work, opening results and inspecting nested content retain their independent behavior.
- Treat a called agent as an ordinary tool invocation. The same agent identity can also run directly as the main agent; placement does not create a different agent type.
- Open actual artifact bodies in a companion panel and retain the conversation while inspecting them.
- Preserve each conversation's draft and reading position when switching conversations. Late replay updates must affect their originating conversation and attempt.
- Keep shared typography, icons, nested spacing, disclosures and anatomy consistent with the completed Acorn family. Match SNC-SPA's established elements and behavior using Acorn styling.
- Make all supported catalog concepts reachable through representative replay conversations. Developer scenario controls belong in an optional development area.

The initial reviewable conversation is: compose and send → streamed main-agent response → ordinary tool and called-agent activity → open an artifact → complete. Stop, retry and conversation switching belong to that same first slice.

## Starting point and source evidence

The following observations were checked on 2026-11-18. Refresh both repositories before implementation; these revisions and conflict counts are checkpoints, not fixed future bases.

| Area | Observed state | Delivery consequence |
| --- | --- | --- |
| Acorn delivery | Branch `andy-codex/tool-call-workbench-20261112`, HEAD `c5316dc776af48665a2bdaa306fc6ad310f0f271`; PR #430 is open and draft. | Preserve the completed parity work and its review history. |
| Acorn main | `e373ec038999b4c5e366baa2aa4163f1df4824cf`; package manifests are at `0.85.3`. The delivery branch has `0.84.1` manifests. | Reconcile current main before choosing a coordinated new release version. |
| Merge simulation | 55 conflicted files; 109 files changed on both sides. Shared elements, generated bindings, examples, styles and tests overlap. | Review automatically merged changes as well as explicit conflicts. Existing branch test results do not validate the reconciled candidate. |
| Earlier branches | The final branch contains the earlier ToolActivity and timeline-family branch heads. | Integrate the final delivery once; do not independently merge all three branches. |
| Standalone app | Existing Vue/Vite application with Acorn Vue bindings, a shared shell and an Acorn consumer-integration workflow. Current main is `0d439f47961515a9d72479e3ed77c0d8ea194b52`. | Add Chat to this repository and reuse its supported app and library integration. |
| App working checkout | Local HEAD `c2472b9d22efa4d2e30efe50a410464a0e9c89df` has substantial unrelated ongoing edits. Its current manifests use Acorn `0.85.3` with package patches. | Start application work in a separate worktree from refreshed main. Do not copy the dirty checkout, manifests or lockfile wholesale. |
| Existing `/chat` work | The working checkout's `src/lib/tool-authoring.ts` assigns `/chat` to tool authoring. The shell already recognizes that route. | Inspect the selected base and preserve tool-authoring entry, prefill, return navigation and draft protection when introducing general Chat. |
| Existing Chat preview | Acorn's `/previews/ES-401/` is a scripted development fixture, with in-memory drafts and files. | Reuse proven behavior through shared owners; the fixture is not an already published production Chat workflow. |

The Acorn source records are:

- [Family completion audit](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/c5316dc776af48665a2bdaa306fc6ad310f0f271/context/snc-spa-family-completion-audit.md).
- [Timeline source-to-owner map](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/c5316dc776af48665a2bdaa306fc6ad310f0f271/context/snc-spa-timeline-parity.md).
- [Artifact body and workflow inventory](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/c5316dc776af48665a2bdaa306fc6ad310f0f271/context/snc-spa-artifact-parity.md).
- [Generic/custom artifact map](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/c5316dc776af48665a2bdaa306fc6ad310f0f271/context/snc-spa-generic-artifact-map.md).
- [Component ownership rules](https://github.com/esconsulting-io/agentflow-ui-neutral/blob/c5316dc776af48665a2bdaa306fc6ad310f0f271/context/component-boundaries.md).

The supplied-UI inventory covers the original 43 timeline roles, including thirteen explicitly identified Acorn extension relationships, and 37 artifact registrations. The completion audit also records the later message-level owners. These are roles and registrations, not counts of newly created components. Preserve the actual body/workflow mappings and supported states; rendering a launcher or export alone does not establish coverage. The SNC-SPA reference is pinned at `66a630e7cb610f07703fcff569897c480fe40c71` and remains read-only.

## Ownership

| Owner | Responsibilities |
| --- | --- |
| Acorn components and composed blocks | Native rendering, accessibility, icons, typography, disclosures, nested spacing, tool/agent bodies, artifact bodies and their local interactions. |
| Shared Chat workflow, developed with its actual app consumer | Standard transcript/Composer arrangement, presentation coordination, scroll and focus handoffs, and bounded extension points justified by the standalone app. |
| Standalone Vue application | Routes, active conversation, accepted transcript state, per-conversation drafts and attachments, selected artifacts, local persistence policy and replay scenarios. Existing authentication and scope boundaries remain app-owned. |
| Replay host | Scripted conversation updates and simulated action outcomes. It supplies prepared state through the same boundary that a future service adapter can consume. |
| Future SDK adapter | Loading authoritative history, translating live events, cancellation and actual operations. This owner is outside the current implementation. |

Conversation execution, result availability, question/approval outcomes, panel visibility and unsaved drafts remain separate state concerns. Acorn's generic `createAcornSession` is a subscription foundation; it does not already implement those Chat domains.

Use existing AppLayout and MainWorkArea geometry. Give the transcript bounded space and make MessageScroller its sole vertical scroll owner. SplitLayout owns primary/companion placement; Panel owns its local surface. Box and Stack provide deliberate inset and peer gaps through shared tokens. Avoid competing parent scroll containers.

Follow the app's [Acorn design extension](../../.agents/skills/acorn-ui-product-design-extension/SKILL.md). Application CSS arranges regions; component styling and shared fixes belong in Acorn. New public APIs or a shared Chat composition must answer Acorn's five component-design questions and ship with their concrete app consumer.

## Proposed delivery sequence

### 1. Prepare and reconcile the Acorn integration

Create an isolated integration worktree and an `andy-codex/` branch. Preserve the finished parity branch as the reference, refresh main and reconcile both histories without rewriting or discarding unrelated work. Resolve shared-owner changes with current main's icon system, typography, tokens, layout fixes, lint rules and release tooling intact.

Review the result by foundations, timeline/agents, artifact bodies, generated bindings and docs/consumers. Regenerate derived outputs using the repository's tools. Prepare an updated PR #430, or clearly document a replacement if its existing branch cannot be reused safely.

**Exit:** a reviewable merge candidate that retains the complete parity scope and passes fresh required checks against its exact source revision. The first kickoff should reach this concrete result rather than stopping at another proposed plan.

### 2. Deliver a verified Acorn package set

After the library integration is accepted and merged, select a new coordinated version and use the repository's publication workflow. Retain all packages required by current main's release set, including its lint package. Verify actual installed archives and matching public references. A documentation deployment does not establish package publication.

The app should pin exact registry versions and its lockfile for release. Reconcile its package patches individually, removing a patch only when its behavior is present in the selected package. Do not change the app's SDK version as part of the UI dependency update.

App development may proceed against exact packed candidate packages through the existing Acorn integration tooling while publication is pending. Keep that source/consumer evidence distinct from a published registry release.

**Exit:** verified shared packages suitable for the standalone app, with package identity and source revision recorded.

### 3. Build the first Chat conversation in the standalone app

Use a separate app worktree and `andy-codex/` branch from refreshed app main. Read the existing shell, route handling, preview/live entry gates and tool-authoring work before assigning the general Chat route. Keep any proposed route coordination explicit and preserve existing handoffs.

Add conversation navigation, the chat header, MessageScroller, public Composer and the companion artifact panel. Develop the minimal shared Chat composition alongside this Vue consumer. Keep the app host small and avoid copying the docs preview controller into product code.

Use fictitious data behind the app's explicit preview/replay entry. Chat must not trigger new Auth0, SDK or business-operation calls. A live entry without the future Chat adapter must report its unavailable state rather than silently substituting replay data.

**Exit:** the complete first conversation described above works in the real app, including stop, retry, drafts, focus, paused reading and conversation switching. Record the chosen reload/persistence behavior without claiming durable server storage.

### 4. Complete catalog coverage in realistic conversations

Map prepared timeline roles and artifact kinds to their existing Acorn owners. Reuse the original inventories to identify any integration gap. Add representative conversations for tools, directly selected main agents, called agents, questions, approvals, connection states, rich content, artifact workflows, comparisons and response actions.

Retain unknown-content fallback, historical and partial results, independent outcomes, manual disclosure choices and content inspection. Simulated approvals and saves must remain identifiable as replay outcomes. Keep scenario controls separate from the normal conversation flow.

**Exit:** the full catalog has an explicit app rendering or scenario mapping, with body interactions and supported states exercised through the actual Vue consumer.

### 5. Review and prepare the standalone release

Review the integrated screen at desktop and narrow sizes, in both themes and with keyboard navigation. Exercise inherited icon visibility, long content, nested disclosures, artifact opening, conversation switching and retained scroll/focus. Fix family-wide presentation issues in shared owners.

Use the selected app revision's required build, unit, lint and browser checks. Re-run installed-package integration after dependency changes. Keep local replay verification distinct from connected authentication, SDK authorization, authoritative persistence and production readiness.

**Exit:** reviewable app changes, a reproducible local preview, exact dependency evidence and a clear account of remaining connected work. Merge, publication and deployment remain explicit rollout actions after their candidates are ready.

### 6. Connect the SDK in a later phase

After the UI is reviewed, add a host adapter for authoritative history, live events and supported intents. The adapter must preserve the same main/called-agent identities and ordinary tool-call representation. Keep SDK imports and service behavior out of neutral UI owners.

Live SDK wiring, connected operation verification and deployment are not part of the present kickoff.

## Acceptance for the UI delivery

- Chat runs inside the existing Standalone App shell using the shared Acorn family.
- A reader can complete the first replay conversation and inspect actual nested tools and artifact bodies.
- MainAgentTurn and AgentCall retain their distinct placement while sharing agent identity and underlying owners.
- Conversation switching preserves the appropriate draft, reading position and selected content; stale updates do not alter a different conversation or attempt.
- Each supported catalog concept has a known renderer and reachable supplied-state scenario, with extensions and compatibility cases identified accurately.
- Shared presentation and keyboard/focus behavior remain consistent across the composed screen.
- Candidate source checks, app browser checks and package-consumer evidence identify the exact revisions they cover.
- Existing app work, route handoffs and package-patch behavior are preserved through the integration.
- Replay evidence does not change existing connected workflow statuses to passed. [The behavior inventory](../behaviors.json) remains canonical for discrete workflow definitions and statuses; [PROJECT_PLAN.md](../../PROJECT_PLAN.md) retains project decisions and evidence.

## Decisions and remaining implementation choices

- **Build Chat in `esconsulting-io/agentflow-standalone-app`.** Reuse its Vue shell and Acorn bindings.
- **Keep the reusable UI in Acorn.** Shared changes should reach Chat and other consumers through their actual owners.
- **Keep ongoing work isolated.** Use separate worktrees and branches for the library integration and the app feature.
- **Finish the UI with replay data first.** SDK wiring and real operations remain deferred.
- **Preserve tool-authoring entry.** The kickoff must inspect committed main and ongoing route ownership before choosing general Chat's exact route arrangement.
- **Select release details against current main.** The next package version, necessary remaining patches and first-slice reload behavior are implementation choices to document with their concrete consumer and evidence.
