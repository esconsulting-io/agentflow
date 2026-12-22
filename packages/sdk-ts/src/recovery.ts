import type { ConversationStreamEvent, ConversationStreamSnapshot } from "./generated/types.gen";
import { StreamProtocolError } from "./sse";

type Message = ConversationStreamSnapshot["messages"][number];
function identity(message: Message) {
  const id = message.id ?? message.message_id ?? message.part_id;
  if (typeof id !== "string" || !id) throw new StreamProtocolError("Missing message identity");
  return id;
}

/** One stream owner per conversation. A reconnect starts with an authoritative snapshot.
 * Messages carry the public content. changed_parts are compact status/feedback patches,
 * never full messages. Only the complete sentinel closes the stream. */
export class ConversationRecovery {
  private seen = new Set<string>();
  private snapshot?: ConversationStreamSnapshot;
  constructor(private readonly conversationId: string) {}

  apply(event: ConversationStreamEvent) {
    if (event.conversation_id !== this.conversationId || !event.event_id)
      throw new StreamProtocolError("Invalid conversation event identity");
    if (this.seen.has(event.event_id)) return;
    switch (event.type) {
      case "conversation_snapshot":
        this.snapshot = event.content;
        break;
      case "conversation_update": {
        const { delta } = event.content;
        if (!this.snapshot || event.content.conversation_id !== this.conversationId)
          throw new StreamProtocolError("Conversation update without matching snapshot");
        if (!delta.messages.length && !delta.removed_message_ids.length) {
          this.snapshot = { ...delta, messages: this.snapshot.messages };
          break;
        }
        const messages = new Map(
          this.snapshot.messages.map((message) => [identity(message), message]),
        );
        for (const id of delta.removed_message_ids) messages.delete(id);
        for (const message of delta.messages) messages.set(identity(message), message);
        this.snapshot = {
          ...delta,
          messages: [...messages.values()].sort((a, b) =>
            typeof a.seq === "number" && typeof b.seq === "number" ? a.seq - b.seq : 0,
          ),
        };
        break;
      }
      case "conversation_stream_complete":
        if (!this.snapshot) throw new StreamProtocolError("Missing conversation snapshot");
        break;
      default:
        throw new StreamProtocolError("Unknown conversation event");
    }
    if (this.snapshot.conversation.id !== this.conversationId)
      throw new StreamProtocolError("Conversation identity changed");
    this.seen.add(event.event_id);
    // Core lists runs newest first. An old cancellation must not override a later success.
    return {
      snapshot: this.snapshot,
      complete: event.type === "conversation_stream_complete",
      latestRunStatus: this.snapshot.runs[0]?.status ?? null,
    };
  }
}
