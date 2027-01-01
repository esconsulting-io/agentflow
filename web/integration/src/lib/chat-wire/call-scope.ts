import type { BaseEvent } from "./chat-events.js";

export function isChildCallEvent(event: BaseEvent): boolean {
  return Boolean(
    event.parent_call_id ||
    (event.call_id && event.root_call_id && event.call_id !== event.root_call_id),
  );
}
