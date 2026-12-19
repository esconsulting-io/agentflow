import { asRecord, requireString } from "./types.ts";
import { nullableDateField, requireBooleanField, requireDateField, requireEnumField, requireIntegerField, requireNullableStringField, requireRecordArrayField, requireRecordField } from "./fields.ts";

export interface ConversationTopicWrite {
  name: string;
  description: string;
  active?: boolean;
  color?: string;
}

export interface ConversationTopic extends ConversationTopicWrite {
  id: string;
  source: "system" | "admin" | "model";
  active: boolean;
  color: string;
}

export interface ConversationTopicSettings {
  enabled: boolean;
  allow_creation: boolean;
  max_topics: number;
}

export interface ConversationTopicIssue {
  conversation_id: string;
  status: "failed" | "too_large" | "dispatching";
  error: string | null;
  updated_at: Date;
}

export interface ConversationTopicProcessingStatus {
  activity_start_at: Date;
  last_run_at: Date | null;
  cycle_pending: boolean;
  run_expires_at: Date | null;
  last_error: string | null;
  last_result: Record<string, number>;
  status_counts: Record<string, number>;
  issues: ConversationTopicIssue[];
}

export interface ConversationTopicOverview {
  settings: ConversationTopicSettings;
  topics: ConversationTopic[];
  processing: ConversationTopicProcessingStatus;
}

export function parseConversationTopic(value: unknown): ConversationTopic {
  const raw: Record<string, unknown> = { active: true, color: "#4285F4", ...asRecord(value, "ConversationTopic") };
  return {
    id: requireString(raw, "id"),
    name: requireString(raw, "name"),
    description: requireString(raw, "description"),
    source: requireEnumField(raw, "source", ["system", "admin", "model"]),
    active: requireBooleanField(raw, "active"),
    color: requireString(raw, "color"),
  };
}

export function parseConversationTopicOverview(value: unknown): ConversationTopicOverview {
  const raw = asRecord(value, "ConversationTopicOverview");
  const settings: Record<string, unknown> = { enabled: false, allow_creation: true, max_topics: 30, ...requireRecordField(raw, "settings") };
  return {
    settings: {
      enabled: requireBooleanField(settings, "enabled"),
      allow_creation: requireBooleanField(settings, "allow_creation"),
      max_topics: requireIntegerField(settings, "max_topics", 1),
    },
    topics: requireRecordArrayField(raw, "topics").map(parseConversationTopic),
    processing: parseConversationTopicProcessingStatus(requireRecordField(raw, "processing")),
  };
}

export function parseConversationTopicProcessingStatus(
  raw: Record<string, unknown>,
): ConversationTopicProcessingStatus {
  return {
    activity_start_at: requireDateField(raw, "activity_start_at"),
    last_run_at: nullableDateField(raw, "last_run_at"),
    cycle_pending: requireBooleanField(raw, "cycle_pending"),
    run_expires_at: nullableDateField(raw, "run_expires_at"),
    last_error: requireNullableStringField(raw, "last_error"),
    last_result: requireIntegerRecordField(raw, "last_result"),
    status_counts: requireIntegerRecordField(raw, "status_counts"),
    issues: requireRecordArrayField(raw, "issues").map((issue) => ({
      conversation_id: requireString(issue, "conversation_id"),
      status: requireEnumField(issue, "status", ["failed", "too_large", "dispatching"] as const),
      error: requireNullableStringField(issue, "error"),
      updated_at: requireDateField(issue, "updated_at"),
    })),
  };
}

export function requireIntegerRecordField(
  record: Record<string, unknown>,
  key: string,
): Record<string, number> {
  const value = requireRecordField(record, key);
  for (const [entryKey, entry] of Object.entries(value)) {
    if (!Number.isInteger(entry)) throw new TypeError(`${key}.${entryKey} must be an integer`);
  }
  return value as Record<string, number>;
}
