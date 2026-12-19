import { assertOnlyKeys, type CatalogResourceSource, nullableRecordField, nullableStringField, parseJsonObject, parseNullableJsonObjectField, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableDateField, requireNullableStringField, requireRecordArrayField, requireRecordField, requireStringArrayField, RESOURCE_SOURCES } from "./fields.ts";
import { parseResourceAgentRef, type ResourceAgentRef } from "./agents.ts";
import { type ScopeRef } from "./resources/admin_scopes.ts";
import { asRecord, asRecordArray, type JsonValue, requireString } from "./types.ts";
import { ARTIFACT_AUTO_OPEN_VALUES, type ArtifactAutoOpen } from "./artifacts/types.ts";
import { type ConversationArtifactRef, type ConversationDisplayMetadata, parseConversationArtifactRef } from "./conversations.ts";

export interface Artifact {
  id: string;
  conversation_id: string;
  artifact_type: string;
  content: Record<string, unknown>;

  content_hash: string;
  state: Record<string, unknown>;
  preview: Record<string, unknown> | null;
  created_by_part_id: string | null;
  updated_by_part_id: string | null;
  created_at: string | null;

  updated_at: string | null;
}

export interface ArtifactStateUpdateResult extends Artifact {
  resolved_review_marker_id: string | null;
}

export type CustomArtifactTone = "neutral" | "positive" | "warning" | "critical" | "info";

export type CustomArtifactDateStyle = "short" | "medium" | "long";

export interface CustomArtifactChoiceOption {
  value: string;
  label: string;
}

export interface CustomArtifactStatusOption extends CustomArtifactChoiceOption {
  tone: CustomArtifactTone;
}

export interface CustomArtifactFieldBase {
  key: string;
  label: string;
}

export interface CustomArtifactTextField extends CustomArtifactFieldBase {
  kind: "text";
}

export interface CustomArtifactNumberField extends CustomArtifactFieldBase {
  kind: "number";
  decimal_places: number;
}

export interface CustomArtifactCurrencyField extends CustomArtifactFieldBase {
  kind: "currency";
  currency: string;
  decimal_places: number;
}

export interface CustomArtifactPercentageField extends CustomArtifactFieldBase {
  kind: "percentage";
  decimal_places: number;
}

export interface CustomArtifactDateField extends CustomArtifactFieldBase {
  kind: "date";
  date_style: CustomArtifactDateStyle;
}

export interface CustomArtifactStatusField extends CustomArtifactFieldBase {
  kind: "status";
  options: CustomArtifactStatusOption[];
}

export interface CustomArtifactListField extends CustomArtifactFieldBase {
  kind: "list";
}

export interface CustomArtifactSelectField extends CustomArtifactFieldBase {
  kind: "select";
  options: CustomArtifactChoiceOption[];
  helper_text: string | null;
  required: boolean;
}

export type CustomArtifactField =
  | CustomArtifactTextField
  | CustomArtifactNumberField
  | CustomArtifactCurrencyField
  | CustomArtifactPercentageField
  | CustomArtifactDateField
  | CustomArtifactStatusField
  | CustomArtifactListField
  | CustomArtifactSelectField;

export interface CustomArtifactSection {
  key: string;
  title: string;
  description: string | null;
  fields: CustomArtifactField[];
}

export interface CustomArtifactRenderSpec {
  version: 1;
  sections: CustomArtifactSection[];
}

export type ArtifactTypeDisplayMode = "panel" | "inline";

export interface ArtifactTypeSummary {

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
  owner_scope: ScopeRef | null;

  archived: boolean;
  label: string;
  inline_title: string;
  icon: string;
  default_status: string;
  in_progress_status: string;
  actions: Record<string, string | null>;
  action_names: string[];
  action_metadata: Record<string, Record<string, JsonValue>>;
  state_actions: Record<string, string | null>;
  event_actions: string[];
  backend_actions: string[];
  requires_review: boolean;
  review_resolves_on: string[];
  supports_streaming: boolean;
  display_mode: ArtifactTypeDisplayMode;
  auto_open: ArtifactAutoOpen;
  stream_progress: boolean;
  stream_result: boolean;
  summarizer_name: string | null;
  has_custom_renderer: boolean;
  render_spec: CustomArtifactRenderSpec | null;
  example_content: Record<string, JsonValue> | null;
  mdx_source: string | null;
  example_data: Record<string, JsonValue> | null;
  required_tools: string[];
  required_skills: string[];
  llm_authored: boolean;
}

export interface ArtifactTypeDetail extends ArtifactTypeSummary {
  body: string;
}

export function artifactRefsFrom(
  displayMetadata: ConversationDisplayMetadata,
  raw: Record<string, unknown>,
): ConversationArtifactRef[] {
  if (Array.isArray(displayMetadata.artifact_refs) && displayMetadata.artifact_refs.length > 0) {
    return displayMetadata.artifact_refs;
  }
  return asRecordArray(raw["artifact_refs"] ?? raw["artifacts"]).map(parseConversationArtifactRef);
}

export function parseArtifact(value: unknown): Artifact {
  const raw = asRecord(value, "Artifact");
  return {
    id: requireString(raw, "id"),
    conversation_id: requireString(raw, "conversation_id"),
    artifact_type: requireString(raw, "artifact_type"),
    content: requireRecordField(raw, "content"),
    content_hash: requireString(raw, "content_hash"),
    state: requireRecordField(raw, "state"),
    preview: nullableRecordField(raw, "preview"),
    created_by_part_id: nullableStringField(raw, "created_by_part_id"),
    updated_by_part_id: nullableStringField(raw, "updated_by_part_id"),
    created_at: nullableStringField(raw, "created_at"),
    updated_at: nullableStringField(raw, "updated_at"),
  };
}

export function requireExactNonEmptyString(
  raw: Record<string, unknown>,
  key: string,
  label: string,
  maxLength?: number,
): string {
  const value = requireExactStringField(raw, key);
  if (value.length === 0 || value !== value.trim()) {
    throw new TypeError(`${label}.${key} must be non-empty without surrounding whitespace`);
  }
  if (maxLength !== undefined && value.length > maxLength) {
    throw new TypeError(`${label}.${key} must be at most ${maxLength} characters`);
  }
  return value;
}

export function requireCustomArtifactKey(
  raw: Record<string, unknown>,
  key: string,
  label: string,
): string {
  const value = requireExactNonEmptyString(raw, key, label, 64);
  if (!/^[a-z_][a-z0-9_]*$/.test(value)) {
    throw new TypeError(`${label}.${key} must use lowercase snake_case`);
  }
  return value;
}

export function parseCustomArtifactChoiceOption(
  value: unknown,
  label: string,
  withTone: boolean,
): CustomArtifactChoiceOption | CustomArtifactStatusOption {
  const raw = asRecord(value, label);
  assertOnlyKeys(raw, withTone ? ["value", "label", "tone"] : ["value", "label"], label);
  const option = {
    value: requireExactNonEmptyString(raw, "value", label, 64),
    label: requireExactNonEmptyString(raw, "label", label, 100),
  };
  if (!/^[a-z0-9]+(?:_[a-z0-9]+)*$/.test(option.value)) {
    throw new TypeError(`${label}.value must use lowercase snake_case`);
  }
  if (!withTone) return option;
  return {
    ...option,
    tone: requireEnumField(raw, "tone", [
      "neutral",
      "positive",
      "warning",
      "critical",
      "info",
    ] as const),
  };
}

export function parseCustomArtifactField(value: unknown, label: string): CustomArtifactField {
  const raw = asRecord(value, label);
  const kind = requireEnumField(raw, "kind", [
    "text",
    "number",
    "currency",
    "percentage",
    "date",
    "status",
    "list",
    "select",
  ] as const);
  const base = {
    key: requireCustomArtifactKey(raw, "key", label),
    label: requireExactNonEmptyString(raw, "label", label, 100),
  };
  if (kind === "text" || kind === "list") {
    assertOnlyKeys(raw, ["key", "label", "kind"], label);
    return { ...base, kind };
  }
  if (kind === "number" || kind === "percentage") {
    assertOnlyKeys(raw, ["key", "label", "kind", "decimal_places"], label);
    const decimalPlaces =
      raw["decimal_places"] === undefined
        ? kind === "percentage"
          ? 0
          : 2
        : requireIntegerField(raw, "decimal_places", 0);
    if (decimalPlaces > 4) throw new TypeError(`${label}.decimal_places must be at most 4`);
    return { ...base, kind, decimal_places: decimalPlaces };
  }
  if (kind === "currency") {
    assertOnlyKeys(raw, ["key", "label", "kind", "currency", "decimal_places"], label);
    const currency = requireExactStringField(raw, "currency");
    if (!/^[A-Z]{3}$/.test(currency)) {
      throw new TypeError(`${label}.currency must be a three-letter uppercase currency code`);
    }
    const decimalPlaces =
      raw["decimal_places"] === undefined ? 2 : requireIntegerField(raw, "decimal_places", 0);
    if (decimalPlaces > 4) throw new TypeError(`${label}.decimal_places must be at most 4`);
    return { ...base, kind, currency, decimal_places: decimalPlaces };
  }
  if (kind === "date") {
    assertOnlyKeys(raw, ["key", "label", "kind", "date_style"], label);
    return {
      ...base,
      kind,
      date_style:
        raw["date_style"] === undefined
          ? "medium"
          : requireEnumField(raw, "date_style", ["short", "medium", "long"] as const),
    };
  }
  if (kind === "status") {
    assertOnlyKeys(raw, ["key", "label", "kind", "options"], label);
    if (!Array.isArray(raw["options"])) throw new TypeError(`${label}.options must be an array`);
    const options = raw["options"].map((option, index) =>
      parseCustomArtifactChoiceOption(option, `${label}.options[${index}]`, true),
    ) as CustomArtifactStatusOption[];
    if (options.length < 2 || options.length > 12) {
      throw new TypeError(`${label}.options must contain between 2 and 12 entries`);
    }
    if (new Set(options.map(({ value }) => value)).size !== options.length) {
      throw new TypeError(`${label}.options values must be unique`);
    }
    return {
      ...base,
      kind,
      options,
    };
  }
  assertOnlyKeys(raw, ["key", "label", "kind", "options", "helper_text", "required"], label);
  if (!Array.isArray(raw["options"])) throw new TypeError(`${label}.options must be an array`);
  const helperText = raw["helper_text"];
  if (helperText !== undefined && helperText !== null && typeof helperText !== "string") {
    throw new TypeError(`${label}.helper_text must be a string or null`);
  }
  const options = raw["options"].map((option, index) =>
    parseCustomArtifactChoiceOption(option, `${label}.options[${index}]`, false),
  ) as CustomArtifactChoiceOption[];
  if (options.length < 2 || options.length > 20) {
    throw new TypeError(`${label}.options must contain between 2 and 20 entries`);
  }
  if (new Set(options.map(({ value }) => value)).size !== options.length) {
    throw new TypeError(`${label}.options values must be unique`);
  }
  if (
    typeof helperText === "string" &&
    (helperText.length === 0 || helperText !== helperText.trim())
  ) {
    throw new TypeError(`${label}.helper_text must be non-empty without surrounding whitespace`);
  }
  if (typeof helperText === "string" && helperText.length > 240) {
    throw new TypeError(`${label}.helper_text must be at most 240 characters`);
  }
  return {
    ...base,
    kind,
    options,
    helper_text: helperText === undefined ? null : helperText,
    required: raw["required"] === undefined ? true : requireBooleanField(raw, "required"),
  };
}

export function parseCustomArtifactRenderSpec(value: unknown): CustomArtifactRenderSpec {
  const raw = asRecord(value, "render_spec");
  assertOnlyKeys(raw, ["version", "sections"], "render_spec");
  const sections = requireRecordArrayField(raw, "sections").map((section, index) => {
    const label = `render_spec.sections[${index}]`;
    assertOnlyKeys(section, ["key", "title", "description", "fields"], label);
    const description = section["description"];
    if (description !== undefined && description !== null && typeof description !== "string") {
      throw new TypeError(`${label}.description must be a string or null`);
    }
    if (
      typeof description === "string" &&
      (description.length === 0 || description !== description.trim())
    ) {
      throw new TypeError(`${label}.description must be non-empty without surrounding whitespace`);
    }
    if (typeof description === "string" && description.length > 240) {
      throw new TypeError(`${label}.description must be at most 240 characters`);
    }
    const fields = requireRecordArrayField(section, "fields").map((field, fieldIndex) =>
      parseCustomArtifactField(field, `${label}.fields[${fieldIndex}]`),
    );
    if (fields.length < 1 || fields.length > 12) {
      throw new TypeError(`${label}.fields must contain between 1 and 12 entries`);
    }
    return {
      key: requireCustomArtifactKey(section, "key", label),
      title: requireExactNonEmptyString(section, "title", label, 100),
      description: description === undefined ? null : description,
      fields,
    };
  });
  if (sections.length < 1 || sections.length > 6) {
    throw new TypeError("render_spec.sections must contain between 1 and 6 entries");
  }
  if (new Set(sections.map(({ key }) => key)).size !== sections.length) {
    throw new TypeError("render_spec section keys must be unique");
  }
  const fields = sections.flatMap((section) => section.fields);
  if (fields.length > 12) throw new TypeError("render_spec cannot contain more than 12 fields");
  if (new Set(fields.map(({ key }) => key)).size !== fields.length) {
    throw new TypeError("render_spec field keys must be unique");
  }
  return { version: requireLiteralField(raw, "version", 1), sections };
}

export function validateCustomArtifactExample(
  renderSpec: CustomArtifactRenderSpec,
  exampleContent: Record<string, JsonValue>,
): void {
  const fields = renderSpec.sections.flatMap((section) => section.fields);
  const expected = new Set(fields.map(({ key }) => key));
  const actual = new Set(Object.keys(exampleContent));
  const missing = [...expected].filter((key) => !actual.has(key));
  const unknown = [...actual].filter((key) => !expected.has(key));
  if (missing.length > 0 || unknown.length > 0) {
    throw new TypeError(
      `example_content keys must exactly match render_spec` +
        (missing.length > 0 ? `; missing: ${missing.join(", ")}` : "") +
        (unknown.length > 0 ? `; unknown: ${unknown.join(", ")}` : ""),
    );
  }
  for (const field of fields) {
    const item = exampleContent[field.key];
    if (field.kind === "list") {
      if (
        !Array.isArray(item) ||
        item.length === 0 ||
        item.some((part) => typeof part !== "string" || !part.trim())
      ) {
        throw new TypeError(`example_content.${field.key} must be a non-empty array of strings`);
      }
    } else if (field.kind === "number" || field.kind === "currency") {
      if (typeof item !== "number" || !Number.isFinite(item)) {
        throw new TypeError(`example_content.${field.key} must be a finite number`);
      }
    } else if (field.kind === "percentage") {
      if (typeof item !== "number" || !Number.isFinite(item) || item < 0 || item > 100) {
        throw new TypeError(`example_content.${field.key} must be between 0 and 100`);
      }
    } else if (field.kind === "date") {
      if (typeof item !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(item)) {
        throw new TypeError(`example_content.${field.key} must use YYYY-MM-DD`);
      }
      const year = Number(item.slice(0, 4));
      const parsed = new Date(`${item}T00:00:00.000Z`);
      if (
        year < 1 ||
        Number.isNaN(parsed.valueOf()) ||
        parsed.toISOString().slice(0, 10) !== item
      ) {
        throw new TypeError(`example_content.${field.key} must use a valid YYYY-MM-DD date`);
      }
    } else if (field.kind === "status" || field.kind === "select") {
      if (item === null && field.kind === "select" && !field.required) continue;
      if (typeof item !== "string" || !field.options.some(({ value }) => value === item)) {
        throw new TypeError(`example_content.${field.key} must be a declared option value`);
      }
    } else if (typeof item !== "string" || item.trim().length === 0) {
      throw new TypeError(`example_content.${field.key} must be a non-empty string`);
    }
  }
}

export function parseOwnerScopeRef(value: unknown): ScopeRef {
  const raw = asRecord(value, "ScopeRef");
  assertOnlyKeys(raw, ["provider", "scope_type", "scope_id"], "ScopeRef");
  return {
    provider: requireString(raw, "provider"),
    scope_type: requireString(raw, "scope_type"),
    scope_id: requireString(raw, "scope_id"),
  };
}

export const ARTIFACT_TYPE_DISPLAY_MODES = ["panel", "inline"] as const;

export function parseStringOrNullRecord(value: unknown, label: string): Record<string, string | null> {
  const raw = asRecord(value, label);
  return Object.fromEntries(
    Object.entries(raw).map(([key, item]) => {
      if (item !== null && typeof item !== "string") {
        throw new TypeError(`${label}.${key} must be a string or null`);
      }
      return [key, item];
    }),
  );
}

export function parseArtifactTypeSummary(value: unknown): ArtifactTypeSummary {
  const raw = asRecord(value, "ArtifactTypeSummary");
  const rawRenderSpec = raw["render_spec"] ?? null;
  const rawExampleContent = raw["example_content"] ?? null;
  if ((rawRenderSpec === null) !== (rawExampleContent === null)) {
    throw new TypeError(
      "render_spec and example_content must either both be objects or both be null",
    );
  }
  const renderSpec = rawRenderSpec === null ? null : parseCustomArtifactRenderSpec(rawRenderSpec);
  const exampleContent = rawExampleContent === null ? null : parseNullableJsonObjectField(raw, "example_content");
  if (renderSpec !== null && exampleContent !== null) {
    validateCustomArtifactExample(renderSpec, exampleContent);
  }
  const actionMetadata = requireRecordField(raw, "action_metadata");
  const ownerScope = raw["owner_scope"];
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
    owner_scope: ownerScope === null ? null : parseOwnerScopeRef(ownerScope),
    archived: requireBooleanField(raw, "archived"),
    label: requireExactStringField(raw, "label"),
    inline_title: requireExactStringField(raw, "inline_title"),
    icon: requireExactStringField(raw, "icon"),
    default_status: requireExactStringField(raw, "default_status"),
    in_progress_status: requireExactStringField(raw, "in_progress_status"),
    actions: parseStringOrNullRecord(raw["actions"], "actions"),
    action_names: requireStringArrayField(raw, "action_names"),
    action_metadata: Object.fromEntries(
      Object.entries(actionMetadata).map(([name, metadata]) => [
        name,
        parseJsonObject(asRecord(metadata, `action_metadata.${name}`), `action_metadata.${name}`),
      ]),
    ),
    state_actions: parseStringOrNullRecord(raw["state_actions"], "state_actions"),
    event_actions: requireStringArrayField(raw, "event_actions"),
    backend_actions: requireStringArrayField(raw, "backend_actions"),
    requires_review: requireBooleanField(raw, "requires_review"),
    review_resolves_on: requireStringArrayField(raw, "review_resolves_on"),
    supports_streaming: requireBooleanField(raw, "supports_streaming"),
    display_mode: requireEnumField(raw, "display_mode", ARTIFACT_TYPE_DISPLAY_MODES),
    auto_open: parseArtifactAutoOpen(raw["auto_open"]),
    stream_progress: requireBooleanField(raw, "stream_progress"),
    stream_result: requireBooleanField(raw, "stream_result"),
    summarizer_name: requireNullableStringField(raw, "summarizer_name"),
    has_custom_renderer: requireBooleanField(raw, "has_custom_renderer"),
    render_spec: renderSpec,
    example_content: exampleContent,
    mdx_source: requireNullableStringField(raw, "mdx_source"),
    example_data: parseNullableJsonObjectField(raw, "example_data"),
    required_tools: requireStringArrayField(raw, "required_tools"),
    required_skills: requireStringArrayField(raw, "required_skills"),
    llm_authored: requireBooleanField(raw, "llm_authored"),
  };
}

export function parseArtifactTypeDetail(value: unknown): ArtifactTypeDetail {
  const raw = asRecord(value, "ArtifactTypeDetail");
  return { ...parseArtifactTypeSummary(raw), body: requireExactStringField(raw, "body") };
}

export function parseArtifactAutoOpen(value: unknown): ArtifactAutoOpen {
  if (typeof value !== "string" || !ARTIFACT_AUTO_OPEN_VALUES.includes(value as ArtifactAutoOpen)) {
    throw new TypeError(`auto_open must be one of: ${ARTIFACT_AUTO_OPEN_VALUES.join(", ")}`);
  }
  return value as ArtifactAutoOpen;
}

export function parseArtifactStateUpdateResult(value: unknown): ArtifactStateUpdateResult {
  const raw = asRecord(value, "ArtifactStateUpdateResult");
  return {
    ...parseArtifact(raw),
    resolved_review_marker_id: requireNullableStringField(raw, "resolved_review_marker_id"),
  };
}

export function requireLiteralField<const T extends string | number>(
  record: Record<string, unknown>,
  key: string,
  expected: T,
): T {
  if (record[key] !== expected) {
    throw new TypeError(`${key} must be ${JSON.stringify(expected)}`);
  }
  return expected;
}
