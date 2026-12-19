# The comparison workspace closes, the retained list and section navigation return with the same query/sort/scroll, and focus returns to the selected record or search.

Behavior `lab.experiments.detail.close`, parent `LAB-02`, planned connected definition `e2e/lab.experiments.detail.close`. The [inventory](../behaviors.json) is canonical. Definition reviewed; preview and approval approved on 2026-11-09 when the user accepted the preview and requested standalone integration. Local demo implementation is available; connected E2E is unverified. Live implementation Goal and human QA have not started.

## Behavior


## Standalone demo implementation

[Open the app](http://127.0.0.1:5198/lab/experiments). [AgentLabWorkspace.vue](../../src/components/lab/AgentLabWorkspace.vue) implements this browse behavior in the shared shell. Experiment detail uses the shared [workspace](../../src/components/lab/ExperimentDetailWorkspace.vue). Validated preview mode uses labeled JSON fixtures through an abortable demo repository, with real load/error/empty outcomes and no fixture-state or role switches.

The local definition `local/lab.experiments.detail.close` is in [agent-lab.spec.ts](../../tests/browser/agent-lab.spec.ts). The [integration record](../../PROJECT_PLAN.md#agent-lab-standalone-implementation-2026-11-09) records verification and limits. It does not execute `e2e/lab.experiments.detail.close` or establish live identity, authorization, hierarchy filtering, persistence or SDK behavior.
A user closes experiments detail with Close or Escape. The comparison workspace closes, the retained list and section navigation return with the same query/sort/scroll, and focus returns to the selected record or search.

- Authorized workspace; preview fixtures represent saved comparisons, not live runs.

The [source-alignment record](../../PROJECT_PLAN.md#agent-lab-behavior-by-behavior-source-alignment-2026-11-09) explains SNC-SPA's full-work-area takeover. The [opening brief](lab.experiments.detail.open.md) defines the workspace structure. The catalog stays mounted but hidden while the experiment is open; it returns with retained context when the workspace closes. The earlier record-summary companion design is superseded for experiments. Explorer keeps its separate companion transcript.

## Preview and acceptance

[Open preview v2](http://127.0.0.1:5208/lab/experiments). Exercise this exact trigger/result independently with two- and three-candidate saved comparisons. Preserve the query/sort/scroll and correct identity through the relevant close, selection, direct-link or history transition. Verify a usable focus destination after Close/Escape. Unknown IDs offer unavailable with Close; after direct reload, search is the return-focus fallback when no launcher was captured.

The preview uses local fictitious data only. Source historical/draft/streaming transitions and all writes are separate future design work. Runtime config, Auth0 and SDK clients are not imported by this entry. Local checks and source evidence are recorded in the project record; they do not establish connected acceptance. Preserve the one planned connected mapping `e2e/lab.experiments.detail.close`.
