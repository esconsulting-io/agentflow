import { labConversationPageSize } from "./agent-lab.ts";
import type { LabConversation, LabRepository } from "./agent-lab.ts";
import type { ExplorerMessage, ExplorerRepository, ExplorerRow } from "./admin-explorer.ts";
import { ExplorerUnavailableError } from "./admin-explorer.ts";
import { demoLabTopics, demoTopicId } from "./demo-lab-topics.ts";

const ownerIdsByName = new Map([
  ["Maya Chen", "afp:v1:human:ZGVtbw:b3duZXI:bWF5YQ"],
  ["Jordan Lee", "afp:v1:human:ZGVtbw:b3duZXI:am9yZGFu"],
  ["Sam Rivera", "afp:v1:human:ZGVtbw:b3duZXI:c2Ft"],
]);
const owners = new Map([...ownerIdsByName].map(([name, id]) => [id, name]));
const demoRecordedScope = {
  status: "recorded" as const,
  version: 1 as const,
  path: [
    { provider: "demo", scope_type: "product", scope_id: "atlas", display_name: "Atlas" },
    { provider: "demo", scope_type: "team", scope_id: "customer-success", display_name: "Customer success" },
  ],
};

function row(value: LabConversation): ExplorerRow {
  return {
    id: value.id, title: value.title, ownerId: ownerIdsByName.get(value.owner) ?? value.owner, owner: value.owner, agentId: null, agent: value.agent,
    created: value.updated, updated: value.updated, scope: demoRecordedScope,
    feedback: value.feedback === "Positive" ? ["positive"] : value.feedback === "Negative" ? ["negative"] : [],
  };
}

export function createDemoAdminExplorer(repository: LabRepository): ExplorerRepository {
  return {
    mode: "demo",
    async authorize(signal) {
      signal.throwIfAborted();
      return { topics: demoLabTopics, agentNames: new Map(), previewOwners: owners };
    },
    async list(filters, position, signal, preview) {
      const loaded = await repository.listConversations(signal);
      const query = preview?.query.trim().toLocaleLowerCase() ?? "";
      const rows = loaded.filter(item => {
        const day = item.updated.slice(0, 10);
        const itemOwnerId = ownerIdsByName.get(item.owner) ?? item.owner;
        const ownerMatch = filters.ownerIds.length
          ? filters.ownerIds.includes(itemOwnerId) || filters.ownerIds.includes(item.owner)
          : !filters.legacyOwner || filters.legacyOwner === "all" || filters.legacyOwner === item.owner || filters.legacyOwner === itemOwnerId;
        return item.title.toLocaleLowerCase().includes(query) &&
          ownerMatch &&
          (!filters.feedback || item.feedback.toLowerCase() === filters.feedback) &&
          (!filters.topicId || filters.topicId === demoTopicId(item.id)) &&
          (!filters.createdFrom || day >= filters.createdFrom) && (!filters.createdBefore || day < filters.createdBefore);
      });
      if (preview?.sort) {
        const key = preview.sort, sign = preview.direction === "asc" ? 1 : -1;
        rows.sort((a, b) => sign * (a[key].localeCompare(b[key]) || a.id.localeCompare(b.id)));
      }
      const offset = position && "preview" in position ? position.preview : 0;
      const end = offset + labConversationPageSize;
      return { rows: rows.slice(offset, end).map(row), total: rows.length, next: rows.length > end ? { preview: end } : null };
    },
    async detail(id, signal) {
      const loaded = await repository.listConversations(signal);
      const result = loaded.find(item => item.id === id);
      if (!result) throw new ExplorerUnavailableError();
      const messages: ExplorerMessage[] = result.turns.flatMap((turn, index) => {
        const base = { partId: null, requestPartId: null, trace: [], contextCallId: null, contextTokens: null };
        return [
          { ...base, id: "prompt-" + index, role: "user", text: turn.prompt, feedback: null },
          ...turn.lanes.map((lane, laneIndex): ExplorerMessage => ({
            ...base, id: index + "-" + laneIndex, role: "assistant", text: lane.error ?? lane.content,
            feedback: lane.feedback === "Positive" ? "positive" : lane.feedback === "Negative" ? "negative" : null,
          })),
        ];
      });
      return { row: row(result), messages };
    },
    async info(id, signal) {
      const loaded = await repository.listConversations(signal);
      const result = loaded.find(item => item.id === id);
      if (!result) throw new ExplorerUnavailableError();
      const messages = result.turns.reduce((count, turn) => count + 1 + turn.lanes.length, 0);
      return {
        ownerId: ownerIdsByName.get(result.owner) ?? result.owner,
        cost: (messages * 0.0014).toFixed(5),
        messages,
        toolCalls: result.turns.length,
        artifacts: 0,
        duration: Math.max(12, messages * 18),
      };
    },
    async assignments(ids, signal) {
      signal.throwIfAborted();
      return new Map(ids.map(id => [id, demoLabTopics.filter(topic => topic.id === demoTopicId(id))]));
    },
  };
}
