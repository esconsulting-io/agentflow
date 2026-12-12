// Compile against the installed .d.ts. An SSE-only operation yields decoded events.
import {
  getRunEventsApiV1RunsRunIdEventsGet,
  type RunStreamEvent,
} from "@es-agentflow/sdk";

type Stream = Awaited<
  ReturnType<typeof getRunEventsApiV1RunsRunIdEventsGet>
>["stream"];
type Item = Stream extends AsyncGenerator<infer Event> ? Event : never;
type Exact<A, B> = (<T>() => T extends A ? 1 : 2) extends <T>() => T extends B
  ? 1
  : 2
  ? true
  : false;
export const hasDecodedRunEvents: Exact<Item, RunStreamEvent> = true;
