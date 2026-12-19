import type { ConversationTopicOverview } from "./responses/topics.ts";
import { demoLabTopics } from "./demo-lab-topics.ts";
import { topicColors, type TaggingModel, type TopicsRepository } from "./conversation-topics.ts";

export function createDemoTopicsRepository(): TopicsRepository {
  const state: ConversationTopicOverview = {
    settings: { enabled: true, allow_creation: true, max_topics: 30 },
    topics: [
      { id: "other", name: "Other", description: "No specific topic fits.", active: true, color: "#616161", source: "system" },
      ...demoLabTopics.map((topic, index) => ({ ...topic, color: topicColors[index]!, description: `Conversations about ${topic.name.toLowerCase()}.`, source: "admin" as const })),
    ],
    processing: {
      activity_start_at: new Date("2026-10-20T12:00:00Z"), last_run_at: new Date("2026-11-27T15:00:00Z"),
      run_expires_at: null, cycle_pending: false, last_error: null, last_result: {}, status_counts: { succeeded: 36 }, issues: [],
    },
  };
  const model: TaggingModel = { saved: "openai/gpt-5.4-mini", options: [{ id: "openai/gpt-5.4-mini", name: "GPT-5.4 mini" }] };
  return {
    async read() { return structuredClone(state); },
    async saveSettings(settings) { state.settings = { ...settings }; },
    async saveTopic(id, topic) {
      if (id) {
        const existing = state.topics.find(row => row.id === id);
        if (existing) Object.assign(existing, topic);
      } else {
        state.topics.push({ ...topic, id: crypto.randomUUID(), source: "admin", active: true, color: topic.color ?? "#4285F4" });
      }
    },
    async readModel() { return structuredClone(model); },
    async saveModel(value) { model.saved = value; },
  };
}
