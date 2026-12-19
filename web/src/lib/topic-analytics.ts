import { routedViews } from './routed-views.ts';
import { retainScope } from "./workspace-scope.ts";

export const topicAnalyticsPath = routedViews.analytics.path;
export const analyticsRanges = [
  { days: 28, label: "Last 4 weeks" },
  { days: 84, label: "Last 12 weeks" },
  { days: 364, label: "Last year" },
] as const;
export type AnalyticsRange = typeof analyticsRanges[number]["days"];
export interface AnalyticsBounds { start: string; end: string }
export type AnalyticsFeedback = "positive" | "negative";
type FeedbackCounts = Record<AnalyticsFeedback, number>;
export type FeedbackQuality = FeedbackCounts & { responses: number };

export interface AnalyticsTopic {
  id: string;
  name: string;
  active: boolean;
  counts: number[];
  feedback: FeedbackCounts;
}

export interface TopicAnalytics {
  weeks: string[];
  conversations: number[];
  classified: number[];
  topics: AnalyticsTopic[];
  unclassified_feedback?: FeedbackCounts;
  feedback_quality?: FeedbackQuality;
}

export interface TopicAnalyticsRepository {
  read(bounds: AnalyticsBounds, signal: AbortSignal, options?: { force?: boolean }): Promise<TopicAnalytics>;
}

export class TopicAnalyticsError extends Error {
  readonly kind: "denied" | "session" | "unavailable" | "error";
  constructor(kind: TopicAnalyticsError["kind"]) {
    super("Topic analytics could not be loaded.");
    this.kind = kind;
  }
}

const day = 86_400_000;
const isoDate = (time: number) => new Date(time).toISOString().slice(0, 10);
const dayTime = (date: string) => Date.parse(date + "T00:00:00Z");

export function analyticsBounds(days: AnalyticsRange, now = new Date()): AnalyticsBounds {
  const end = new Date(now);
  end.setUTCHours(0, 0, 0, 0);
  end.setUTCDate(end.getUTCDate() + 1);
  return { start: isoDate(end.valueOf() - days * day), end: isoDate(end.valueOf()) };
}

function readDay(value: string) {
  const time = dayTime(value);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || !Number.isFinite(time) || isoDate(time) !== value) {
    throw new RangeError("Invalid analytics date.");
  }
  return time;
}

export function analyticsWeeks(bounds: AnalyticsBounds): string[] {
  const start = readDay(bounds.start), end = readDay(bounds.end);
  if (end <= start || end - start > 366 * day) throw new RangeError("Invalid analytics range.");
  const daysFromMonday = (new Date(start).getUTCDay() + 6) % 7;
  const weeks: string[] = [];
  for (let week = start - daysFromMonday * day; week < end; week += 7 * day) weeks.push(isoDate(week));
  return weeks;
}

export function analyticsExplorerPath(bounds: AnalyticsBounds, topicId: string, contextSearch: string, week?: string, feedback?: AnalyticsFeedback) {
  let { start, end } = bounds;
  if (week !== undefined) {
    if (!analyticsWeeks(bounds).includes(week)) throw new RangeError("Week is outside the report.");
    const nextMonday = isoDate(dayTime(week) + 7 * day);
    start = week > start ? week : start;
    end = nextMonday < end ? nextMonday : end;
  }
  const params = new URLSearchParams({ topicId, createdFrom: start, createdBefore: end });
  if (feedback) params.set("feedback", feedback);
  return retainScope(`/lab/explorer?${params}`, contextSearch);
}

export const analyticsSum = (values: readonly number[]) => values.reduce((total, value) => total + value, 0);
export const topicShare = (count: number, base: number) => base ? Math.round((count / base) * 1000) / 1000 : 0;
export const analyticsTopicLabel = (topic: AnalyticsTopic) => topic.active ? topic.name : `${topic.name} (archived)`;

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
const count = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
const text = (value: unknown): value is string => typeof value === "string" && value.trim().length > 0;

function counts(value: unknown, length: number): value is number[] {
  return Array.isArray(value) && value.length === length && value.every(count) && Number.isSafeInteger(analyticsSum(value));
}

function readFeedback(value: unknown): FeedbackCounts {
  if (!record(value) || !count(value.positive) || !count(value.negative) || !Number.isSafeInteger(value.positive + value.negative)) {
    throw new TypeError("Invalid topic analytics feedback.");
  }
  return { positive: value.positive, negative: value.negative };
}

function readFeedbackQuality(value: unknown): FeedbackQuality {
  const feedback = readFeedback(value);
  if (!record(value) || !count(value.responses) || feedback.positive + feedback.negative > value.responses) {
    throw new TypeError("Invalid topic analytics feedback quality.");
  }
  return { ...feedback, responses: value.responses };
}

export function parseTopicAnalytics(value: unknown, bounds: AnalyticsBounds): TopicAnalytics {
  const weeks = analyticsWeeks(bounds);
  if (!record(value) || !Array.isArray(value.weeks) || value.weeks.length !== weeks.length ||
      !weeks.every((week, index) => week === (value.weeks as unknown[])[index]) ||
      !counts(value.conversations, weeks.length) || !counts(value.classified, weeks.length) || !Array.isArray(value.topics)) {
    throw new TypeError("Invalid topic analytics report.");
  }
  const { conversations, classified } = value;
  if (classified.some((total, index) => total > conversations[index])) throw new TypeError("Invalid topic analytics coverage.");

  const topics: AnalyticsTopic[] = value.topics.map(topic => {
    if (!record(topic) || !text(topic.id) || !text(topic.name) || typeof topic.active !== "boolean" ||
        !counts(topic.counts, weeks.length) || topic.counts.some((total, index) => total > classified[index])) {
      throw new TypeError("Invalid topic analytics series.");
    }
    return { id: topic.id, name: topic.name, active: topic.active, counts: topic.counts, feedback: readFeedback(topic.feedback) };
  });
  if (new Set(topics.map(topic => topic.id)).size !== topics.length) throw new TypeError("Invalid topic analytics identities.");
  return {
    weeks,
    conversations,
    classified,
    topics,
    ...(value.unclassified_feedback === undefined ? {} : { unclassified_feedback: readFeedback(value.unclassified_feedback) }),
    ...(value.feedback_quality === undefined ? {} : { feedback_quality: readFeedbackQuality(value.feedback_quality) }),
  };
}
