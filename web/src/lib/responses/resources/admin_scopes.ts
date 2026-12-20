import type { JsonObject, JsonValue } from "../types.ts";
import { isRecord } from "../types.ts";

export type ScopedResourceBindingAction = "add" | "remove" | "override";

export type ScopedResourceBindingActionInput =
  | ScopedResourceBindingAction
  | "include"
  | "enable"
  | "exclude"
  | "disable"
  | "replace";

export type EffectiveConfigSourceType = "tenant_baseline" | "override";

export type ResourceDecisionStrategy = "enablement" | "catalog" | "configuration" | "partitioned";

export type EffectiveResourceSourceType = "inherited" | "local";

export interface ScopeLevel {
  can_enter?: boolean | null;
  can_create?: boolean | null;
  can_grant?: boolean | null;
  id: string;
  label: string;
  description: string | null;
  parent_level_id: string | null;
  required: boolean;
  placeholder: string | null;
  search_placeholder: string | null;
  empty_label: string | null;
  metadata: JsonObject;
}

export interface ScopeProvider {
  id: string;
  provider_id: string;
  label: string;
  display_name: string;
  description: string | null;
  levels: ScopeLevel[];
  metadata: JsonObject;
}

export interface ScopeProviderList {
  providers: ScopeProvider[];
}

export type ScopeRef = import("@es-agentflow/sdk").ScopeRef;

export interface ScopeRefInput {
  scope_type: string;
  scope_id: string;
  provider?: string | null;
  provider_id?: string | null;
}

export interface ScopeOption {
  id: string;
  label: string;
  value: string;
  level_id: string;
  display_name: string;
  description: string | null;
  parent_level_id: string | null;
  parent_value: string | null;
  disabled: boolean;
  metadata: JsonObject;
  ref: ScopeRef;
  parent_ref: ScopeRef | null;
}

export interface ScopeOptionList {
  items: ScopeOption[];
  options: ScopeOption[];
}

export interface ScopePathQuery {
  provider_id: string;
  scope_type: string;
  scope_id: string;
}

export interface ScopePath {
  provider_id: string;
  scope: ScopeRef;
  path: ScopeRef[];
  segments: ScopeOption[];
  resolved: boolean;
}

export interface EffectiveConfigSource {
  source_type: EffectiveConfigSourceType;
  provider: string | null;
  scope_type: string | null;
  scope_id: string | null;
  display_name: string | null;
  document: JsonObject;
  override_id: string | null;
}

export interface ScopedResourceBinding {
  id: string | null;
  provider: string;
  scope_type: string;
  scope_id: string;
  resource_type: string;
  resource_id: string;
  binding_action: ScopedResourceBindingAction;
  binding_document: JsonObject;
  inheritance_policy: string;
  included_external_scope_ids: string[];
  excluded_external_scope_ids: string[];
  created_at: Date | null;
  updated_at: Date | null;
}

export interface EffectiveConfig {
  provider_id: string;
  path: ScopeRef[];
  config: JsonObject;
  sources: EffectiveConfigSource[];
  resource_bindings: ScopedResourceBinding[];
  resource_decisions: EffectiveResourceDecision[];
  tool_decisions: EffectiveToolDecision[];
}

interface EffectiveResourceDecisionBase {
  version: "v1";
  resource_type: string;
  resource_id: string;
  binding_action: ScopedResourceBindingAction;
  enabled: boolean | null;
  binding_document: JsonObject;
  source_type: EffectiveResourceSourceType;
  provider: string;
  scope_type: string;
  scope_id: string;
  binding_id: string | null;
}

export interface RegisteredEffectiveResourceDecision extends EffectiveResourceDecisionBase {
  registered: true;
  strategy: ResourceDecisionStrategy;
}

export interface UnregisteredEffectiveResourceDecision extends EffectiveResourceDecisionBase {
  registered: false;
  strategy: null;
}

export type EffectiveResourceDecision =
  | RegisteredEffectiveResourceDecision
  | UnregisteredEffectiveResourceDecision;

export type EffectiveToolDecision = Omit<
  RegisteredEffectiveResourceDecision,
  "version" | "strategy" | "registered"
>;

export interface ScopedConfigOverride {
  id: string | null;
  provider: string;
  scope_type: string;
  scope_id: string;
  display_name: string | null;
  override_document: JsonObject;
  created_by_user_id: string | null;
  updated_by_user_id: string | null;
  created_at: Date | null;
  updated_at: Date | null;
  lock_version: number;
}

export interface ScopedConfigOverrideResult {
  provider_id: string;
  scope_type: string;
  scope_id: string;
  override: ScopedConfigOverride | null;
}

export interface ScopedResourceBindingRequest extends ScopePathQuery {
  resource_type: string;
  resource_id: string;
  binding_action?: ScopedResourceBindingActionInput | null;
  binding_document?: JsonObject;
  inheritance_policy?: string | null;
  binding?: ScopedResourceBindingActionInput | null;
  action?: ScopedResourceBindingActionInput | null;
  included_external_scope_ids?: string[];
  excluded_external_scope_ids?: string[];
  path?: ScopeRefInput[];
}

export interface ScopedResourceBindingDeleteQuery extends ScopePathQuery {
  resource_type: string;
  resource_id: string;
  path?: ScopeRefInput[];
}

export interface DeleteResult {
  deleted: boolean;
}

export function parseScopeProviderList(value: unknown): ScopeProviderList {
  const raw = exactRecord(value, ["providers"], "scope provider list");
  return { providers: recordArray(raw, "providers", parseScopeProvider) };
}

export function parseScopeOptionList(value: unknown): ScopeOptionList {
  const raw = exactRecord(value, ["items", "options"], "scope option list");
  return {
    items: recordArray(raw, "items", parseScopeOption),
    options: recordArray(raw, "options", parseScopeOption),
  };
}

export function parseScopePath(value: unknown): ScopePath {
  const raw = exactRecord(
    value,
    ["provider_id", "scope", "path", "segments", "resolved"],
    "scope path",
  );
  return {
    provider_id: stringField(raw, "provider_id"),
    scope: parseScopeRef(raw["scope"]),
    path: recordArray(raw, "path", parseScopeRef),
    segments: recordArray(raw, "segments", parseScopeOption),
    resolved: booleanField(raw, "resolved"),
  };
}

export function parseEffectiveConfig(value: unknown): EffectiveConfig {
  const raw = exactRecord(
    value,
    [
      "provider_id",
      "path",
      "config",
      "sources",
      "resource_bindings",
      "resource_decisions",
      "tool_decisions",
    ],
    "effective config",
  );
  return {
    provider_id: stringField(raw, "provider_id"),
    path: recordArray(raw, "path", parseScopeRef),
    config: jsonObjectField(raw, "config"),
    sources: recordArray(raw, "sources", parseEffectiveConfigSource),
    resource_bindings: recordArray(raw, "resource_bindings", parseScopedResourceBinding),
    resource_decisions: recordArray(raw, "resource_decisions", parseEffectiveResourceDecision),
    tool_decisions: recordArray(raw, "tool_decisions", parseEffectiveToolDecision),
  };
}

export function parseEffectiveResourceDecision(value: unknown): EffectiveResourceDecision {
  const raw = exactRecord(
    value,
    [
      "version",
      "resource_type",
      "resource_id",
      "strategy",
      "binding_action",
      "enabled",
      "binding_document",
      "source_type",
      "provider",
      "scope_type",
      "scope_id",
      "binding_id",
      "registered",
    ],
    "effective resource decision",
  );
  const registered = booleanField(raw, "registered");
  const strategy =
    raw["strategy"] === null
      ? null
      : enumField(raw, "strategy", ["enablement", "catalog", "configuration", "partitioned"]);
  const common = parseEffectiveResourceDecisionFields(raw);
  if (registered && strategy !== null) return { ...common, registered: true, strategy };
  if (!registered && strategy === null) return { ...common, registered: false, strategy: null };
  throw new TypeError("registered must be true exactly when strategy is present");
}

export function parseScopedConfigOverrideResult(value: unknown): ScopedConfigOverrideResult {
  const raw = exactRecord(
    value,
    ["provider_id", "scope_type", "scope_id", "override"],
    "scoped config override result",
  );
  return {
    provider_id: stringField(raw, "provider_id"),
    scope_type: stringField(raw, "scope_type"),
    scope_id: stringField(raw, "scope_id"),
    override: raw["override"] === null ? null : parseScopedConfigOverride(raw["override"]),
  };
}

export function parseScopedConfigOverride(value: unknown): ScopedConfigOverride {
  const fields = exactRecord(
    value,
    [
      "id",
      "provider",
      "scope_type",
      "scope_id",
      "display_name",
      "override_document",
      "created_by_user_id",
      "updated_by_user_id",
      "created_at",
      "updated_at",
      "lock_version",
    ],
    "scoped config override",
  );
  const raw: Record<string, unknown> = { id: null, display_name: null, created_by_user_id: null, updated_by_user_id: null, created_at: null, updated_at: null, lock_version: 1, ...fields };
  return {
    id: nullableStringField(raw, "id"),
    provider: stringField(raw, "provider"),
    scope_type: stringField(raw, "scope_type"),
    scope_id: stringField(raw, "scope_id"),
    display_name: nullableStringField(raw, "display_name"),
    override_document: jsonObjectField(raw, "override_document"),
    created_by_user_id: nullableStringField(raw, "created_by_user_id"),
    updated_by_user_id: nullableStringField(raw, "updated_by_user_id"),
    created_at: nullableDateField(raw, "created_at"),
    updated_at: nullableDateField(raw, "updated_at"),
    lock_version: integerField(raw, "lock_version", 0),
  };
}

export function parseScopedResourceBinding(value: unknown): ScopedResourceBinding {
  const fields = exactRecord(
    value,
    [
      "id",
      "provider",
      "scope_type",
      "scope_id",
      "resource_type",
      "resource_id",
      "binding_action",
      "binding_document",
      "inheritance_policy",
      "included_external_scope_ids",
      "excluded_external_scope_ids",
      "created_at",
      "updated_at",
    ],
    "scoped resource binding",
  );
  const raw: Record<string, unknown> = { id: null, created_at: null, updated_at: null, ...fields };
  return {
    id: nullableStringField(raw, "id"),
    provider: stringField(raw, "provider"),
    scope_type: stringField(raw, "scope_type"),
    scope_id: stringField(raw, "scope_id"),
    resource_type: stringField(raw, "resource_type"),
    resource_id: stringField(raw, "resource_id"),
    binding_action: enumField(raw, "binding_action", ["add", "remove", "override"]),
    binding_document: jsonObjectField(raw, "binding_document"),
    inheritance_policy: stringField(raw, "inheritance_policy"),
    included_external_scope_ids: stringArrayField(raw, "included_external_scope_ids"),
    excluded_external_scope_ids: stringArrayField(raw, "excluded_external_scope_ids"),
    created_at: nullableDateField(raw, "created_at"),
    updated_at: nullableDateField(raw, "updated_at"),
  };
}

export function parseDeleteResult(value: unknown): DeleteResult {
  const raw = exactRecord(value, ["deleted"], "delete result");
  return { deleted: booleanField(raw, "deleted") };
}

function parseScopeLevel(value: unknown): ScopeLevel {
  const fields = exactRecord(
    value,
    [
      "id",
      "label",
      "description",
      "parent_level_id",
      "required",
      "placeholder",
      "search_placeholder",
      "empty_label", "can_enter", "can_create", "can_grant",
      "metadata",
    ],
    "scope level",
  );
  const raw: Record<string, unknown> = { description: null, parent_level_id: null, required: true, placeholder: null, search_placeholder: null, empty_label: null, metadata: {}, ...fields };
  return {
    id: stringField(raw, "id"),
    label: stringField(raw, "label"),
    description: nullableStringField(raw, "description"),
    parent_level_id: nullableStringField(raw, "parent_level_id"),
    required: booleanField(raw, "required"),
    placeholder: nullableStringField(raw, "placeholder"),
    search_placeholder: nullableStringField(raw, "search_placeholder"),
    ...Object.fromEntries(["can_enter", "can_create", "can_grant"].filter(key => key in fields)
      .map(key => [key, nullableBooleanField(fields, key)])),
    empty_label: nullableStringField(raw, "empty_label"),
    metadata: jsonObjectField(raw, "metadata"),
  };
}

function parseScopeProvider(value: unknown): ScopeProvider {
  const fields = exactRecord(
    value,
    ["id", "provider_id", "label", "display_name", "description", "levels", "metadata"],
    "scope provider",
  );
  const raw: Record<string, unknown> = { description: null, metadata: {}, ...fields };
  return {
    id: stringField(raw, "id"),
    provider_id: stringField(raw, "provider_id"),
    label: stringField(raw, "label"),
    display_name: stringField(raw, "display_name"),
    description: nullableStringField(raw, "description"),
    levels: recordArray(raw, "levels", parseScopeLevel),
    metadata: jsonObjectField(raw, "metadata"),
  };
}

function parseScopeRef(value: unknown): ScopeRef {
  const raw = exactRecord(value, ["provider", "scope_type", "scope_id"], "scope ref");
  return {
    provider: stringField(raw, "provider"),
    scope_type: stringField(raw, "scope_type"),
    scope_id: stringField(raw, "scope_id"),
  };
}

function parseEffectiveResourceDecisionFields(
  raw: Record<string, unknown>,
): EffectiveResourceDecisionBase {
  return {
    version: enumField(raw, "version", ["v1"]),
    resource_type: nonEmptyStringField(raw, "resource_type"),
    resource_id: nonEmptyStringField(raw, "resource_id"),
    binding_action: enumField(raw, "binding_action", ["add", "remove", "override"]),
    enabled: nullableBooleanField(raw, "enabled"),
    binding_document: jsonObjectField(raw, "binding_document"),
    source_type: enumField(raw, "source_type", ["inherited", "local"]),
    provider: nonEmptyStringField(raw, "provider"),
    scope_type: nonEmptyStringField(raw, "scope_type"),
    scope_id: nonEmptyStringField(raw, "scope_id"),
    binding_id: nullableStringField(raw, "binding_id"),
  };
}

function parseEffectiveToolDecision(value: unknown): EffectiveToolDecision {
  const raw = exactRecord(
    value,
    [
      "resource_type",
      "resource_id",
      "binding_action",
      "enabled",
      "binding_document",
      "source_type",
      "provider",
      "scope_type",
      "scope_id",
      "binding_id",
    ],
    "effective tool decision",
  );
  const fields = parseEffectiveResourceDecisionFields({ ...raw, version: "v1" });
  return {
    resource_type: fields.resource_type,
    resource_id: fields.resource_id,
    binding_action: fields.binding_action,
    enabled: fields.enabled,
    binding_document: fields.binding_document,
    source_type: fields.source_type,
    provider: fields.provider,
    scope_type: fields.scope_type,
    scope_id: fields.scope_id,
    binding_id: fields.binding_id,
  };
}

function parseScopeOption(value: unknown): ScopeOption {
  const fields = exactRecord(
    value,
    [
      "id",
      "label",
      "value",
      "level_id",
      "display_name",
      "description",
      "parent_level_id",
      "parent_value",
      "disabled",
      "metadata",
      "ref",
      "parent_ref",
    ],
    "scope option",
  );
  const raw: Record<string, unknown> = { description: null, parent_level_id: null, parent_value: null, disabled: false, metadata: {}, parent_ref: null, ...fields };
  return {
    id: stringField(raw, "id"),
    label: stringField(raw, "label"),
    value: stringField(raw, "value"),
    level_id: stringField(raw, "level_id"),
    display_name: stringField(raw, "display_name"),
    description: nullableStringField(raw, "description"),
    parent_level_id: nullableStringField(raw, "parent_level_id"),
    parent_value: nullableStringField(raw, "parent_value"),
    disabled: booleanField(raw, "disabled"),
    metadata: jsonObjectField(raw, "metadata"),
    ref: parseScopeRef(raw["ref"]),
    parent_ref: raw["parent_ref"] === null ? null : parseScopeRef(raw["parent_ref"]),
  };
}

function parseEffectiveConfigSource(value: unknown): EffectiveConfigSource {
  const raw = exactRecord(
    value,
    [
      "source_type",
      "provider",
      "scope_type",
      "scope_id",
      "display_name",
      "document",
      "override_id",
    ],
    "effective config source",
  );
  return {
    source_type: enumField(raw, "source_type", ["tenant_baseline", "override"]),
    provider: nullableStringField(raw, "provider"),
    scope_type: nullableStringField(raw, "scope_type"),
    scope_id: nullableStringField(raw, "scope_id"),
    display_name: nullableStringField(raw, "display_name"),
    document: jsonObjectField(raw, "document"),
    override_id: nullableStringField(raw, "override_id"),
  };
}

function exactRecord(
  value: unknown,
  allowedKeys: readonly string[],
  label: string,
): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  assertKnownKeys(value, allowedKeys, label);
  return value;
}

function assertKnownKeys(value: object, allowedKeys: readonly string[], label: string): void {
  const allowed = new Set(allowedKeys);
  const unexpected = Object.keys(value).filter((key) => !allowed.has(key));
  if (unexpected.length > 0) {
    throw new TypeError(`${label} contains unsupported field(s): ${unexpected.join(", ")}`);
  }
}

function stringField(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be a string`);
  }
  return value;
}

function nonEmptyStringField(record: Record<string, unknown>, key: string): string {
  return nonEmptyStringValue(stringField(record, key), key);
}

function nonEmptyStringValue(value: unknown, key: string): string {
  if (typeof value !== "string" || value.length === 0 || value !== value.trim()) {
    throw new TypeError(`${key} must be a non-empty string without surrounding whitespace`);
  }
  return value;
}

function nullableStringField(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (value === null) {
    return null;
  }
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be a string or null`);
  }
  return value;
}

function booleanField(record: Record<string, unknown>, key: string): boolean {
  const value = record[key];
  if (typeof value !== "boolean") {
    throw new TypeError(`${key} must be a boolean`);
  }
  return value;
}

function nullableBooleanField(record: Record<string, unknown>, key: string): boolean | null {
  const value = record[key];
  if (value === null || typeof value === "boolean") return value;
  throw new TypeError(`${key} must be a boolean or null`);
}

function integerField(record: Record<string, unknown>, key: string, minimum: number): number {
  const value = record[key];
  if (!Number.isInteger(value) || (value as number) < minimum) {
    throw new TypeError(`${key} must be an integer greater than or equal to ${minimum}`);
  }
  return value as number;
}

function enumField<const T extends string>(
  record: Record<string, unknown>,
  key: string,
  values: readonly T[],
): T {
  const value = stringField(record, key);
  if (!values.includes(value as T)) {
    throw new TypeError(`${key} must be one of: ${values.join(", ")}`);
  }
  return value as T;
}

function stringArrayField(record: Record<string, unknown>, key: string): string[] {
  const value = record[key];
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string")) {
    throw new TypeError(`${key} must be an array of strings`);
  }
  return value.filter((item): item is string => typeof item === "string");
}

function recordArray<T>(
  record: Record<string, unknown>,
  key: string,
  parser: (value: unknown) => T,
): T[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    throw new TypeError(`${key} must be an array`);
  }
  return value.map(parser);
}

function nullableDateField(record: Record<string, unknown>, key: string): Date | null {
  const value = record[key];
  if (value === null) {
    return null;
  }
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be an ISO date-time string or null`);
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    throw new TypeError(`${key} must be a valid ISO date-time string or null`);
  }
  return parsed;
}

function jsonObjectField(record: Record<string, unknown>, key: string): JsonObject {
  const value = record[key];
  if (!isRecord(value) || !isJsonValue(value)) {
    throw new TypeError(`${key} must be a JSON object`);
  }
  return value;
}

function isJsonValue(value: unknown): value is JsonValue {
  if (value === null || typeof value === "string" || typeof value === "boolean") {
    return true;
  }
  if (typeof value === "number") {
    return Number.isFinite(value);
  }
  if (Array.isArray(value)) {
    return value.every(isJsonValue);
  }
  return isRecord(value) && Object.values(value).every(isJsonValue);
}
