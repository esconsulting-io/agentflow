import { asRecord, type ExtensibleRecord, type JsonValue, objectDefault, optionalString, requireString } from "./types.ts";
import { type CatalogResourceSource, parseJsonObject, parseNullableJsonObjectField, requireBooleanField, requireEnumField, requireExactStringField, requireNullableDateField, requireNullableStringField, requireRecordArrayField, requireRecordField, RESOURCE_SOURCES } from "./fields.ts";
import { parseResourceAgentRef, type ResourceAgentRef } from "./agents.ts";

export interface MentionTypeProvider extends ExtensibleRecord {
  key: string;
  label: string;
  description: string;
  generic_search_available: boolean;
  generic_hydration_available: boolean;
  custom_config_available: boolean;
  config_schema: Record<string, unknown>;
  integration_id: string | null;
}

export type MentionTrigger = "@" | "#" | "/";

export interface MentionTypeSummary {

  id: string;
  name: string;
  description: string;
  source: CatalogResourceSource;
  available: boolean;
  editable: boolean;
  default_for_new_agent: boolean;
  agents: ResourceAgentRef[];
  created_at: Date | null;
  updated_at: Date | null;
  label: string;
  trigger: MentionTrigger;
  icon: string;
  icon_color: string;
  provider_key: string;
  display_config: Record<string, JsonValue>;
  drawer_config: Record<string, JsonValue>;
  hover_config: Record<string, JsonValue>;
  enrichment_config: Record<string, JsonValue>;

  ref_config: Record<string, string>;

  searchable: boolean;

  source_connected: boolean;
}

export interface MentionTypeDetail extends MentionTypeSummary {

  source_config: Record<string, JsonValue> | null;
}

export type MentionOptionHoverField = import("@es-agentflow/sdk").MentionOptionHoverField;

export type MentionOptionHover = import("@es-agentflow/sdk").MentionOptionHover;

export interface MentionOption extends ExtensibleRecord {
  id: string;
  name: string;
  subtitle: string | null;
  icon: string | null;
  icon_color: string | null;
  hover?: MentionOptionHover | null;
  metadata: Record<string, unknown>;
}

export function parseMentionTypeProvider(value: unknown): MentionTypeProvider {
  const raw = asRecord(value, "MentionTypeProvider");
  return {
    ...raw,
    key: requireString(raw, "key"),
    label: requireString(raw, "label"),
    description: requireExactStringField(raw, "description"),
    generic_search_available: requireBooleanField(raw, "generic_search_available"),
    generic_hydration_available: requireBooleanField(raw, "generic_hydration_available"),
    custom_config_available: requireBooleanField(raw, "custom_config_available"),
    config_schema: requireRecordField(raw, "config_schema"),
    integration_id: requireNullableStringField(raw, "integration_id"),
  };
}

export function parseMentionTypeSummary(value: unknown): MentionTypeSummary {
  const raw = asRecord(value, "MentionTypeSummary");
  const refConfig = requireRecordField(raw, "ref_config");
  return {
    id: requireString(raw, "id"),
    name: requireString(raw, "name"),
    description: requireExactStringField(raw, "description"),
    source: requireEnumField(raw, "source", RESOURCE_SOURCES),
    available: requireBooleanField(raw, "available"),
    editable: requireBooleanField(raw, "editable"),
    default_for_new_agent: requireBooleanField(raw, "default_for_new_agent"),
    agents: requireRecordArrayField(raw, "agents").map(parseResourceAgentRef),
    created_at: requireNullableDateField(raw, "created_at"),
    updated_at: requireNullableDateField(raw, "updated_at"),
    label: requireString(raw, "label"),
    trigger: requireEnumField(raw, "trigger", MENTION_TRIGGERS),
    icon: requireExactStringField(raw, "icon"),
    icon_color: requireExactStringField(raw, "icon_color"),
    provider_key: requireString(raw, "provider_key"),
    display_config: parseJsonObject(requireRecordField(raw, "display_config"), "display_config"),
    drawer_config: parseJsonObject(requireRecordField(raw, "drawer_config"), "drawer_config"),
    hover_config: parseJsonObject(requireRecordField(raw, "hover_config"), "hover_config"),
    enrichment_config: parseJsonObject(
      requireRecordField(raw, "enrichment_config"),
      "enrichment_config",
    ),
    ref_config: Object.fromEntries(
      Object.keys(refConfig).map((key) => [key, requireExactStringField(refConfig, key)]),
    ),
    searchable: requireBooleanField(raw, "searchable"),
    source_connected: requireBooleanField(raw, "source_connected"),
  };
}

export function parseMentionTypeDetail(value: unknown): MentionTypeDetail {
  const raw = asRecord(value, "MentionTypeDetail");
  return {
    ...parseMentionTypeSummary(raw),
    source_config: parseNullableJsonObjectField(raw, "source_config"),
  };
}

export const MENTION_TRIGGERS = ["@", "#", "/"] as const;

export function parseMentionOptionHoverField(value: unknown): MentionOptionHoverField {
  const raw = asRecord(value, "MentionOptionHoverField");
  return {
    ...raw,
    label: requireString(raw, "label"),
    value: requireString(raw, "value"),
  };
}

export function parseMentionOptionHover(value: unknown): MentionOptionHover {
  const raw = asRecord(value, "MentionOptionHover");
  return {
    ...raw,
    fields: requireRecordArrayField(raw, "fields").map(parseMentionOptionHoverField),
  };
}

export function parseMentionOption(value: unknown): MentionOption {
  const raw = asRecord(value, "MentionOption");
  return {
    ...raw,
    id: requireString(raw, "id"),
    name: requireString(raw, "name"),
    subtitle: optionalString(raw["subtitle"]),
    icon: optionalString(raw["icon"]),
    icon_color: optionalString(raw["icon_color"]),
    hover:
      raw["hover"] === undefined || raw["hover"] === null
        ? null
        : parseMentionOptionHover(raw["hover"]),
    metadata: objectDefault(raw["metadata"]),
  };
}
