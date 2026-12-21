// Compile against the installed .d.ts. An SSE-only operation yields decoded events.
import { getRunEventsApiV1RunsRunIdEventsGet, type RunStreamEvent } from "@es-agentflow/sdk";

type Stream = Awaited<ReturnType<typeof getRunEventsApiV1RunsRunIdEventsGet>>["stream"];
type Item = Stream extends AsyncGenerator<infer Event> ? Event : never;
type Exact<A, B> = (<T>() => T extends A ? 1 : 2) extends <T>() => T extends B ? 1 : 2
  ? true
  : false;
export const hasDecodedRunEvents: Exact<Item, RunStreamEvent> = true;

import {
  chatWithAgentApiV1AgentsAgentIdChatPost as chat,
  streamChatWithAgentApiV1AgentsAgentIdChatPost as streamChat,
  type ChatWithAgentApiV1AgentsAgentIdChatPostData as Chat,
} from "@es-agentflow/sdk";
declare const request: Pick<Chat, "body" | "path">;
chat({ ...request, body: { ...request.body, stream: false, structured_preview: false } });
streamChat({
  ...request,
  body: { ...request.body, stream: true, callback_url: null, callback_secret: null },
});
// @ts-expect-error JSON receipts cannot request an event stream.
chat({ ...request, body: { ...request.body, stream: true } });
// @ts-expect-error Stream helpers cannot request a receipt.
streamChat({ ...request, body: { ...request.body, stream: false } });
