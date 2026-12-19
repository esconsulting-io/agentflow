# An administrator-only message replaces all conversation rows and transcripts.

Behavior `lab.explorer.denied`, parent `LAB-05`, planned connected definition `e2e/lab.explorer.denied`. The [inventory](../behaviors.json) is canonical. Definition reviewed against source and the proposed read-only standalone scope. Preview approval, live implementation Goal, connected verification and human QA remain pending.

## Behavior and scope

A non-administrator opens Explorer or a conversation URL. An administrator-only message replaces all conversation rows and transcripts.

- The role fixture cannot grant live authorization.

Source observations and standalone choices are recorded in [Agent Lab main-page preview](../../PROJECT_PLAN.md#agent-lab-main-page-preview-2026-11-09). The source's existing inbox presentation is adapted to Acorn catalogs and a companion Panel. The preview is isolated from app auth, runtime configuration, SDK clients and customer data.

## Preview and acceptance

[Open preview](http://127.0.0.1:5208/lab/explorer). Source: [AgentLabPreview.vue](../../prototypes/agent-lab/AgentLabPreview.vue). Exercise the exact trigger and expected outcome above independently. Use the preview controls for ready/loading/empty/error and successful/failed retry fixtures. Verify keyboard access, selected identity, retained source context and URL/history where applicable; Close and Escape return focus to the selected link or search/filter fallback.

Combination dimensions: owner: all or one of three; feedback: all, positive, negative, none. Exercise the stated outcome with representative fixtures; preview checks do not establish connected acceptance. Explorer's one-owner control is a proposed first-preview subset; multi-owner selection and directory loading/failure are deferred. Synthetic fixtures establish no tenant or hierarchy authorization.

## Implementation and verification boundary

After concrete preview approval, the selected behavior can enter its dedicated implementation scope. Experiments maps to SDK `agent_lab.list_sessions/get_session`; Explorer maps to tenant-scoped `conversations.list/get/timeline` with owner/feedback filters. Confirm backend permission, pagination, timeline data and resource-specific hierarchy contracts before connection. No creation, run, editing, deletion, feedback write or promotion is included.

Preserve exactly the mapped connected definition `e2e/lab.explorer.denied`; local preview assertions are separate evidence. No live Goal or connected pass is created by this brief.

The 2026-11-09 app integration includes the approved browse surfaces in explicit demo mode, without importing this preview's role switch. This denied-role behavior remains preview-only and pending approval; the fictitious Explorer catalog establishes no administrator authorization. Live Explorer must verify authoritative access before reading conversation data.
