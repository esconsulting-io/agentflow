# Open an existing experiment

Behavior `lab.experiments.detail.open`, parent `LAB-02`, planned connected definition `e2e/lab.experiments.detail.open`. The [inventory](../behaviors.json) is canonical. Definition reviewed; preview and approval approved on 2026-11-09 when the user accepted the preview and requested standalone integration. Local demo implementation is available; connected E2E is unverified. Live implementation Goal and human QA have not started.

## Trigger and visible outcome

A user opens an existing experiment from the list. The experiment expands into a full-work-area comparison workspace with persistent run headers, saved prompt/response turns in matching lanes, and one shared composer region.

- The catalog remains mounted and its query/sort/scroll are retained, but its page and section navigation are hidden while the workspace is open.
- Show experiment title/type and Manual/Auto in the header, the pinned baseline and numbered comparison runs.
- This preview designs opening and reading an existing experiment. Sending, mode changes, run configuration, candidate mutations, writable feedback, traces, recommendations and promotion are separate behaviors.
- Source read-only restrictions differ from preview-disabled controls. No live access, run or persistence is established.

## Source evidence and corrected boundary

The [project source-alignment record](../../PROJECT_PLAN.md#agent-lab-behavior-by-behavior-source-alignment-2026-11-09) records the exact checkout, evidence and design sequence. SNC-SPA `AgentLabPage.vue` sets the experiment panel to `fullWorkArea: true`, and the shared column layout retains mounted primary content behind that takeover. `AgentLabView.vue` hides section navigation while detail is open. `AgentLabChat.vue` supplies persistent run headers, pinned baseline, run pickers/actions, repeated shared prompts in each lane, aligned response rows, one conversation scroller and one shared composer. The former metadata summary beside a visible catalog did not reproduce these source behaviors.

The preview retains native Acorn styling while adopting that workspace structure. Controls for later behaviors show their source placement but remain unavailable. A fixture's saved lane error remains in its own track while the other saved response stays readable. This is a layout preview of reading existing data, not a claim of a working interactive experiment.

## User path and acceptance checks

1. Start at the existing listing with a query, chosen sort and scroll position.
2. Open an experiment by its link or Enter. Its title/type, Manual/Auto region and Close appear in a workspace filling the main work area. The list and section navigation are visually suppressed; app navigation remains available.
3. Identify the baseline by candidate name and Pinned; other headers show Run 2/Run 3 with their selected agents and the locations of Configure/Remove/Add.
4. Read saved turns in order. Each turn repeats the same prompt inside every candidate track, with that candidate's response underneath. A later turn begins after the previous comparison row. In tall workspaces, headers remain above the scrolling transcript; below 600px of allocated height, Panel scrolls headers and turns together so the transcript remains readable. Title/Close and the shared composer stay outside that body scroll.
5. Verify a single shared prompt composer beneath all lanes, with an agent count. Sending, mode changes and candidate actions are unavailable in this preview.
6. Close or press Escape. Return to the same listing query/sort/scroll and selected link, or the search control after reload when no source link was captured. Skip to content targets the active workspace heading while detail is open.
7. Verify direct URLs, reload, unavailable identity and browser history under their separately mapped outcomes.

## Combination coverage

- All three fixture types: compare agents, compare configurations, consistency.
- Two and three candidates; single and multiple saved turns.
- Successful saved responses and one saved lane failure without erasing its successful peer.
- Wide side-by-side tracks and narrow stacked tracks, keeping run identity readable.
- Direct known/unknown URLs, retained listing context, keyboard entry, Close/Escape and history.

Rendering and local checks are recorded in the project record. Fixtures establish no Auth0 identity, tenant/hierarchy authorization, backend pagination or persistence. Source-only historical/draft/streaming transitions require their own later definitions and previews.

## Preview and next behaviors

[Open preview v2](http://127.0.0.1:5208/lab/experiments/onboarding). Source: [ExperimentDetailWorkspace.vue](../../prototypes/agent-lab/ExperimentDetailWorkspace.vue), composed by [AgentLabPreview.vue](../../prototypes/agent-lab/AgentLabPreview.vue). The user approved this concrete v2 layout and requested app integration on 2026-11-09.

After this opening/reading design, select `lab.experiment.prompt.submit` to design sending one shared prompt and displaying independent lane progress. Candidate mutations, configuration, Manual/Auto recommendations, feedback, trace inspection, promotion and creation/draft flows remain separate design passes.


## Standalone demo implementation

[Open the app](http://127.0.0.1:5198/lab/experiments). [AgentLabWorkspace.vue](../../src/components/lab/AgentLabWorkspace.vue) implements this browse behavior in the shared shell. Experiment detail uses the shared [workspace](../../src/components/lab/ExperimentDetailWorkspace.vue). Validated preview mode uses labeled JSON fixtures through an abortable demo repository, with real load/error/empty outcomes and no fixture-state or role switches.

The local definition `local/lab.experiments.detail.open` is in [agent-lab.spec.ts](../../tests/browser/agent-lab.spec.ts). The [integration record](../../PROJECT_PLAN.md#agent-lab-standalone-implementation-2026-11-09) records verification and limits. It does not execute `e2e/lab.experiments.detail.open` or establish live identity, authorization, hierarchy filtering, persistence or SDK behavior.
## SDK and verification boundary

The installed SDK exposes `agent_lab.list_sessions/get_session` and saved message/lane data. Confirm current backend type/lifecycle, lane identity, access and hierarchy contracts before live implementation. This isolated preview imports no Auth0 client, runtime config or SDK transport. Preserve the single planned connected mapping `e2e/lab.experiments.detail.open`; local browser checks cannot close it.
