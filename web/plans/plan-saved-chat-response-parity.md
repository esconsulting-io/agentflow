# Technical plan for saved-response parity in Standalone Chat

Scope comes from the request to match SNC SPA when someone reopens or refreshes a conversation with a reply still running. The plan covers following that reply, showing progress, and settling the turn. The proposed Standalone presentation uses Acorn.

## Backend

### Conversation stream and run identity

Reuse the authenticated Core conversation stream, `GET /api/v1/conversations/{conversation_id}/stream`, through the installed SDK’s `conversations.recover` method. Core opens with the current durable snapshot, sends persisted updates while active, and provides a terminal event. A reconnect starts from a fresh snapshot even if the client supplies a cursor. Core tracks subscriber presence for detached runs, so attaching promptly also matters to keeping a detached response alive. [Core stream contract][core-endpoint] · [Core snapshot and subscriber lifecycle][core-stream] · [SDK recovery][sdk-recover]

The authenticated Standalone Worker already forwards the response body and request abort signal. Follow through the same verified identity, tenant and selected workspace scope used for history reads. The retained run identity from the stream also binds any explicit Stop to the correct conversation and run. [Standalone Worker][worker] · [Verified SDK client][standalone-client]

### Database migrations

The design requires zero migrations and adds zero database writes. The existing Stop action remains the explicit cancellation mutation.

### Workers and background processing

The browser holds the existing scoped stream while the relevant chat view is open. This adds zero workers or scheduled jobs.

## Frontend

### Reference behavior in SNC SPA

| Situation | SNC SPA behavior |
| --- | --- |
| Reopen while the server is still working | The selected conversation follows a read-only updates stream when it has active generation and lacks a local stream owner. The processing state prefers the server’s foreground generation flag when it is available. [Stream selection][snc-select] · [Processing state][snc-processing] |
| No renderable messages yet | An in-flight conversation with an empty transcript shows a centered small spinner with **Working on it...**. The progress treatment also takes precedence over history loading in that empty state. [Transcript rendering][snc-spinner] · [Empty and loading tests][snc-spinner-tests] |
| A checkpoint arrives or the reply settles | Saved messages update in the open transcript. The in-flight last response keeps its active treatment until the root response settles. SNC SPA also uses a five-second passive refresh for eligible external runs, including a final saved read when the run stops. [Stream reconciliation][snc-reconcile] · [Turn completion][snc-completion] · [Passive follow][snc-passive] · [Checkpoint test][snc-checkpoint-test] |

Standalone already follows a detached **local send** through `stream.recover()`. The separate saved-conversation path loads history once, then displays **A saved response is still running.** with **Check saved response**. Opening an already retained conversation currently reuses its cached session. The parity change brings automatic following to that saved-conversation path. [Local-send recovery][standalone-send] · [Saved-history controller][standalone-history] · [Current notice][standalone-notice]

### Follow a saved reply automatically

The Standalone repository owns the scoped read subscription and reduces its snapshots and deltas with the SDK reducer. It projects the saved stream through the same history renderer as the initial timeline read so interleaved tool groups and interaction cards survive a checkpoint. The chat controller owns one observer for the selected saved conversation. It starts after the authorized load reports an active run or a wait the stream can follow. Reopening a cached saved conversation revalidates its activity before settling the display. Local send and cancellation own their own reconciliation, so the observer yields to them. [SDK reducer][sdk-reducer] · [Existing history projection][standalone-projection]

Apply checkpoints only to the selected session and its verified conversation. Keep drafts, attachment state and the reading position while updating saved entries by durable identity. On a switch, close, sign-out or scope change, abort the observer and discard late updates. Closing a view releases the subscription. Stop remains the explicit action that can cancel the backend run.

Use the stream’s run and conversation state to distinguish actively generating, waiting for input, and terminal. Use an authoritative foreground flag when the supported contract provides it. The inspected Standalone summary currently combines general generation with queued, running, and waiting-for-user statuses, so its boolean alone cannot drive the working indicator. Keep the existing submission guard while a saved run is active or its outcome is unconfirmed. [Standalone summary][standalone-summary] · [Core run and stream state][core-snapshot]

### Progress and recovery in the transcript

| Saved response state | Proposed Standalone behavior |
| --- | --- |
| Actively generating, with an empty transcript | Show one centered inline Acorn spinner with **Working on it...**. Keep it distinct from fetching conversation history. [Acorn LoadingIndicator][acorn-spinner] |
| Actively generating, with existing history | Keep history readable. Show progress at the newest pending turn. Once the relevant assistant entry is visible, use `MainAgentTurn`’s live state on that entry. If the run cannot yet be linked to an entry, place one temporary progress row at the transcript tail. [Acorn turn state][acorn-turn] |
| Waiting for user input | Use a quiet waiting treatment when the run explicitly reports that state. Keep read-only and send restrictions tied to the existing access and run state. |
| Completed, stopped or failed | Apply the authoritative saved outcome and clear the progress treatment. Keep the composer’s existing Stop control during generation for an authorized editor or owner when the target run can be identified. |
| Updates cannot be restored | Keep the last accepted transcript and show one recovery alert with **Check saved response**. The action re-reads the conversation, then follows it again if the run remains active. A connection close alone cannot settle the run or enable Send. |

Acorn owns placement inside the transcript. The mounted workspace accepts predefined timeline entries and conversation notices today. Add a small optional transcript-progress state to its existing integration patch for the empty and tail treatments, using the shared spinner. Standalone supplies whether and where the status is needed, and the renderer exposes one status announcement without reannouncing every checkpoint. [Acorn workspace timeline][acorn-timeline]

## Deployment and risks

The main risks are stale checkpoints racing a Stop or switch and a temporary disconnect being interpreted as completion. Extend the existing live Chat HTTP/SSE fixture with a saved run that opens active, publishes a checkpoint, disconnects and reconnects, then settles. The sequence should retain one reply, issue zero new send requests, preserve the draft and prove that only an authoritative terminal state restores Send. The read-only variant should follow the same transcript without exposing Stop. Confirm the existing deployed Core stream emits real checkpoints in a connected smoke test before relying on the new view. [Existing fixture and recovery coverage][standalone-fixture]

[core-endpoint]: https://github.com/esconsulting-io/agentflow/blob/00aca4de2cd255f48378777df569e7f8c48c6906/app/endpoints/conversations.py#L3143-L3196
[core-stream]: https://github.com/esconsulting-io/agentflow/blob/00aca4de2cd255f48378777df569e7f8c48c6906/app/endpoints/conversations.py#L1793-L1824
[core-snapshot]: https://github.com/esconsulting-io/agentflow/blob/00aca4de2cd255f48378777df569e7f8c48c6906/app/endpoints/conversations.py#L1553-L1585
[sdk-recover]: https://github.com/esconsulting-io/agentflow-typescript-sdk/blob/14adfbb60590cec559c11d27931e4dfc9cf6545c/src/resources/conversations.ts#L493
[sdk-reducer]: https://github.com/esconsulting-io/agentflow-typescript-sdk/blob/14adfbb60590cec559c11d27931e4dfc9cf6545c/src/streaming.ts#L281
[worker]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/worker.ts#L145-L161
[standalone-client]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/lib/sdk-chat-repository.ts#L66-L88
[standalone-summary]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/lib/sdk-chat-repository.ts#L90-L113
[standalone-send]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/lib/sdk-chat-repository.ts#L225-L254
[standalone-projection]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/lib/sdk-chat-repository.ts#L38-L56
[standalone-history]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/lib/live-chat.ts#L62-L74
[standalone-notice]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/src/lib/live-chat-workspace-view.ts#L138-L156
[standalone-fixture]: https://github.com/esconsulting-io/agentflow-standalone-app/blob/e864c5a53fa45d9e7eb2cfa8f8b0926fda1a48fd/tests/fixtures/sdk-chat-api.ts#L25-L51
[snc-select]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/ChatInterface.vue#L1457-L1489
[snc-processing]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/ChatInterface.vue#L2868-L2880
[snc-spinner]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/ChatMessageDisplay.vue#L2437-L2454
[snc-spinner-tests]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/__tests__/ChatMessageDisplay.spec.ts#L856-L883
[snc-reconcile]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/ChatInterface.vue#L1499-L1519
[snc-completion]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/MessageContainer.vue#L226-L254
[snc-passive]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/ChatInterface.vue#L2055-L2164
[snc-checkpoint-test]: https://github.com/SynclyUS/snc-spa/blob/e75f519b0982ad59928a8d3757ddb3d1f338feae/src/features/agentflow/components/chat/__tests__/ChatInterface.spec.ts#L8988-L9048
[acorn-spinner]: https://github.com/esconsulting-io/agentflow-ui-neutral/blob/5a7cd69d483e3296ce8043df7df0f08b14764c30/packages/elements/src/loading-indicator.ts#L23-L35
[acorn-turn]: https://github.com/esconsulting-io/agentflow-ui-neutral/blob/5a7cd69d483e3296ce8043df7df0f08b14764c30/packages/elements/src/timeline-composition-types.ts#L80
[acorn-timeline]: https://github.com/esconsulting-io/agentflow-ui-neutral/blob/5a7cd69d483e3296ce8043df7df0f08b14764c30/packages/elements/src/chat-workspace-timeline.ts
