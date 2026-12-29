import type { ChatRepository } from "@es-agentflow/workspace/conversation";

const agent = { id: "advisor", name: "Advisor" };
const conversation = { id: "saved", agentId: agent.id, agentName: agent.name,
  title: "Inspection", canSend: true, active: false };

export const repository: ChatRepository = {
  key: "inspection",
  async list() { return { agent, conversations: [conversation], nextCursor: null }; },
  async load(id) {
    if (id !== conversation.id) throw new Error("Unknown conversation");
    return { conversation, entries: [{ id: "reply", kind: "assistant", name: agent.name,
      text: "Inspection complete", status: "completed",
      artifacts: [{ id: "check", type: "inspection", title: "Report", state: "ready" }],
    }] };
  },
  async artifact(id, artifactId) {
    if (id !== conversation.id || artifactId !== "check") throw new Error("Unknown report");
    return { id: artifactId, type: "inspection", title: "Report", content: "Passed", generating: false };
  },
  async send() { throw new Error("Opening a saved conversation must not send a message"); },
  retire() {},
};
