# The full-work-area comparison and retained query/sort resolve from the URL; an unknown experiment shows unavailable with a usable close action.

Behavior `lab.experiments.detail.deeplink`, parent `LAB-02`, planned connected definition `e2e/lab.experiments.detail.deeplink`. The [inventory](../behaviors.json) is canonical. Definition reviewed; preview and approval approved on 2026-11-09 when the user accepted the preview and requested standalone integration. Local demo implementation is available; connected E2E is unverified. Live implementation Goal and human QA have not started.

## Behavior


## Standalone demo implementation

[Open the app](http://127.0.0.1:5198/lab/experiments). [AgentLabWorkspace.vue](../../src/components/lab/AgentLabWorkspace.vue) implements this browse behavior in the shared shell. Experiment detail uses the shared [workspace](../../src/components/lab/ExperimentDetailWorkspace.vue). Validated preview mode uses labeled JSON fixtures through an abortable demo repository, with real load/error/empty outcomes and no fixture-state or role switches.

The local definition `local/lab.experiments.detail.deeplink` is in [agent-lab.spec.ts](../../tests/browser/agent-lab.spec.ts). The [integration record](../../PROJECT_PLAN.md#agent-lab-standalone-implementation-2026-11-09) records verification and limits. It does not execute `e2e/lab.experiments.detail.deeplink` or establish live identity, authorization, hierarchy filtering, persistence or SDK behavior.
A user opens or reloads a saved experiment URL. The full-work-area comparison and retained query/sort resolve from the URL; an unknown experiment shows unavailable with a usable close action.

- Read-only browsing; creation, runs, feedback writes and promotion are separate workflows.

The [source-alignment record](../../PROJECT_PLAN.md#agent-lab-behavior-by-behavior-source-alignment-2026-11-09) explains SNC-SPA's full-work-area takeover. The [opening brief](lab.experiments.detail.open.md) defines the workspace structure. The catalog stays mounted but hidden while the experiment is open; it returns with retained context when the workspace closes. The earlier record-summary companion design is superseded for experiments. Explorer keeps its separate companion transcript.

## Preview and acceptance

[Open preview v2](http://127.0.0.1:5208/lab/experiments). Exercise this exact trigger/result independently with two- and three-candidate saved comparisons. Preserve the query/sort/scroll and correct identity through the relevant close, selection, direct-link or history transition. Verify a usable focus destination after Close/Escape. Unknown IDs offer unavailable with Close; after direct reload, search is the return-focus fallback when no launcher was captured.

The preview uses local fictitious data only. Source historical/draft/streaming transitions and all writes are separate future design work. Runtime config, Auth0 and SDK clients are not imported by this entry. Local checks and source evidence are recorded in the project record; they do not establish connected acceptance. Preserve the one planned connected mapping `e2e/lab.experiments.detail.deeplink`.
