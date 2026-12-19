# The catalog shows experiments with identity and last-updated time.

Behavior `lab.experiments.list`, parent `LAB-01`, planned connected definition `e2e/lab.experiments.list`. The [inventory](../behaviors.json) is canonical. Definition reviewed; preview and approval approved on 2026-11-09 when the user accepted the preview and requested standalone integration. Local demo implementation is available; connected E2E is unverified. Live implementation Goal and human QA have not started.

## Behavior and scope

A user opens the experiments catalog. The catalog shows experiments with identity and last-updated time.

- Authorized workspace; preview fixtures represent saved comparisons, not live runs.

Source observations and standalone choices are recorded in [Agent Lab main-page preview](../../PROJECT_PLAN.md#agent-lab-main-page-preview-2026-11-09). The source's inbox presentation is adapted to the approved Acorn catalog. Opening a selected experiment now follows the separately reviewed full-work-area workspace in preview v2. The preview is isolated from app auth, runtime configuration, SDK clients and customer data.

## Preview and acceptance

[Open preview](http://127.0.0.1:5208/lab/experiments). Source: [AgentLabPreview.vue](../../prototypes/agent-lab/AgentLabPreview.vue). Exercise the exact trigger and expected outcome above independently. Use the preview controls for ready/loading/empty/error and successful/failed retry fixtures. Verify keyboard access, selected identity, retained source context and URL/history where applicable; Close and Escape return focus to the selected link or search/filter fallback.

Combination dimensions: comparison: agents, configurations, consistency; candidates: two or three. Exercise the stated outcome with representative fixtures; preview checks do not establish connected acceptance. Explorer's one-owner control is a proposed first-preview subset; multi-owner selection and directory loading/failure are deferred. Synthetic fixtures establish no tenant or hierarchy authorization.

## Implementation and verification boundary

For a later connected implementation, the selected behavior retains its dedicated scope. Experiments maps to SDK `agent_lab.list_sessions/get_session`; Explorer maps to tenant-scoped `conversations.list/get/timeline` with owner/feedback filters. Confirm backend permission, pagination, timeline data and resource-specific hierarchy contracts before connection. No creation, run, editing, deletion, feedback write or promotion is included.

Preserve exactly the mapped connected definition `e2e/lab.experiments.list`; local preview assertions are separate evidence. No live Goal or connected pass is created by this brief.


## Standalone demo implementation

[Open the app](http://127.0.0.1:5198/lab/experiments). [AgentLabWorkspace.vue](../../src/components/lab/AgentLabWorkspace.vue) implements this browse behavior in the shared shell. Experiment detail uses the shared [workspace](../../src/components/lab/ExperimentDetailWorkspace.vue). Validated preview mode uses labeled JSON fixtures through an abortable demo repository, with real load/error/empty outcomes and no fixture-state or role switches.

The local definition `local/lab.experiments.list` is in [agent-lab.spec.ts](../../tests/browser/agent-lab.spec.ts). The [integration record](../../PROJECT_PLAN.md#agent-lab-standalone-implementation-2026-11-09) records verification and limits. It does not execute `e2e/lab.experiments.list` or establish live identity, authorization, hierarchy filtering, persistence or SDK behavior.
