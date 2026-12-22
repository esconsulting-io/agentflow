import type { ConversationTopic, ConversationTopicOverview, ConversationTopicSettings, ConversationTopicWrite } from "./responses/topics.ts";
import { routedViews } from "./routed-views.ts";

export const topicsPath = routedViews.topics.path;
export const taggingModelSection = "tagging-model";
export const taggingModelPath = routedViews.modelAccess.regions['tagging-model'].reviewPath;
export function isTaggingModelRoute(pathname: string, search: string) {
  return pathname === routedViews.modelAccess.path && new URLSearchParams(search).get("section") === taggingModelSection;
}
export const reservedTopicId = "other";
export const topicColorOptions = [
  { value: "#4285F4", label: "Blue" },
  { value: "#F4511E", label: "Red orange" },
  { value: "#0A8043", label: "Dark green" },
  { value: "#8E24AA", label: "Purple" },
  { value: "#F09301", label: "Amber" },
  { value: "#009688", label: "Teal" },
  { value: "#D81B60", label: "Pink" },
  { value: "#3F51B4", label: "Indigo" },
  { value: "#C0CA33", label: "Lime" },
  { value: "#795548", label: "Brown" },
  { value: "#AD1557", label: "Raspberry" },
  { value: "#D51600", label: "Red" },
  { value: "#E67C73", label: "Coral" },
  { value: "#EF6C00", label: "Orange" },
  { value: "#F6BF26", label: "Gold" },
  { value: "#E4C441", label: "Mustard" },
  { value: "#7CB342", label: "Leaf green" },
  { value: "#34B679", label: "Jade green" },
  { value: "#039BE5", label: "Sky blue" },
  { value: "#7986CB", label: "Periwinkle" },
  { value: "#B39DDB", label: "Lavender" },
  { value: "#9E69AF", label: "Orchid" },
  { value: "#616161", label: "Charcoal" },
  { value: "#A79B8D", label: "Taupe" },
];
export const topicColors = topicColorOptions.map(({ value }) => value);

export function nextTopicColor(topics: readonly ConversationTopic[]) {
  const activeColors = new Set(topics.filter(topic => topic.active).map(topic => topic.color.toUpperCase()));
  return topicColors.slice(0, 10).find(color => !activeColors.has(color)) ?? topicColors[0]!;
}

export interface TaggingModel {
  saved: string | null;
  options: { id: string; name: string; provider?: string }[];
}

export interface TopicsRepository {
  read(signal: AbortSignal): Promise<ConversationTopicOverview>;
  saveSettings(settings: ConversationTopicSettings, signal: AbortSignal): Promise<void>;
  saveTopic(id: string | undefined, topic: ConversationTopicWrite, signal: AbortSignal): Promise<void>;
  readModel(signal: AbortSignal): Promise<TaggingModel>;
  saveModel(model: string | null, expected: string | null, signal: AbortSignal): Promise<void>;
}

export class TopicsRequestError extends Error {
  get status() { return this.response.status; }
  readonly response: Response;
  readonly retryable?: boolean;
  readonly retry_after_seconds?: number;
  readonly body: unknown;
  constructor(response: Response, body: unknown) {
    super("The conversation topics request failed.");
    this.response = response;
    this.body = body;
    if (body && typeof body === "object") {
      const detail = "detail" in body && body.detail && typeof body.detail === "object" ? body.detail : body;
      const retryable = "retryable" in detail ? detail.retryable : "retryable" in body ? body.retryable : undefined;
      const delay = "retry_after_seconds" in detail ? detail.retry_after_seconds : "retry_after_seconds" in body ? body.retry_after_seconds : undefined;
      if (typeof retryable === "boolean") this.retryable = retryable;
      if (typeof delay === "number" && Number.isFinite(delay) && delay >= 0) this.retry_after_seconds = delay;
    }
  }
}

export class TopicsAccessError extends Error {}
export class TaggingModelConflict extends Error {
  readonly saved: string | null;
  constructor(saved: string | null) { super("The tagging model changed.");this.saved = saved; }
}

export interface TopicDraft {
  original?: ConversationTopic;
  name: string;
  description: string;
  color: string;
  returnFocus: HTMLElement;
}

const topicConflicts = new Set([
  "Archive topics before lowering the category limit.",
  "Other is a reserved topic name. Choose a different name.",
  "Topic does not exist.",
  "The active topic limit has been reached.",
  "A topic with this name already exists.",
]);

export function topicConflictMessage(error: unknown) {
  if (!(error instanceof TopicsRequestError) || error.response.status !== 409 || !error.body || typeof error.body !== "object" || !("detail" in error.body)) return "";
  const detail = error.body.detail;
  return typeof detail === "string" && topicConflicts.has(detail) ? ` ${detail}` : "";
}
