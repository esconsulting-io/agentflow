import type { LabRepository } from "./agent-lab.ts";
import { demoLabTopics, demoTopicId } from "./demo-lab-topics.ts";
import { analyticsWeeks, type TopicAnalyticsRepository } from "./topic-analytics.ts";

const weekDuration = 7 * 86_400_000;

export function createDemoTopicAnalytics(repository: Pick<LabRepository, "listConversations">): TopicAnalyticsRepository {
  return {
    async read(bounds, signal) {
      const weeks = analyticsWeeks(bounds);
      const firstWeek = Date.parse(weeks[0]);
      const records = await repository.listConversations(signal);
      signal.throwIfAborted();

      const conversations = weeks.map(() => 0);
      const classified = weeks.map(() => 0);
      const topics = demoLabTopics.map(topic => ({
        ...topic, counts: weeks.map(() => 0), feedback: { positive: 0, negative: 0 },
      }));
      const unclassified = { positive: 0, negative: 0 };
      const quality = { responses: 0, positive: 0, negative: 0 };
      for (const record of records) {
        const date = record.updated.slice(0, 10);
        if (date < bounds.start || date >= bounds.end) continue;
        const week = Math.floor((Date.parse(date) - firstWeek) / weekDuration);
        conversations[week] += 1;
        const topic = topics.find(topic => topic.id === demoTopicId(record.id));
        if (topic) {
          topic.counts[week] += 1;
          classified[week] += 1;
        }
        const feedback = topic?.feedback ?? unclassified;
        for (const { lanes } of record.turns) {
          for (const response of lanes) {
            if (response.error || !response.content.trim()) continue;
            quality.responses += 1;
            if (response.feedback === "Positive") {
              quality.positive += 1;
              feedback.positive += 1;
            } else if (response.feedback === "Negative") {
              quality.negative += 1;
              feedback.negative += 1;
            }
          }
        }
      }
      const total = (counts: number[]) => counts.reduce((sum, count) => sum + count, 0);
      const rankedTopics = topics.filter(topic => total(topic.counts) > 0)
        .sort((a, b) => total(b.counts) - total(a.counts) || a.name.localeCompare(b.name));
      return { weeks, conversations, classified, topics: rankedTopics,
        unclassified_feedback: unclassified, feedback_quality: quality };
    },
  };
}
