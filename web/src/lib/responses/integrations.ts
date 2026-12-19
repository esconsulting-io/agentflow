import { isObject, nullableIntegerField, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableStringField, requireRecordArrayField, requireStringArrayField } from "./fields.ts";
import { asRecord, asRecordArray, dateOrNull, type ExtensibleRecord, optionalString, requireString, stringArray } from "./types.ts";

export type ToolIntegrationAvailabilitySource =
  | "tenant"
  | "platform"
  | "default"
  | "shared"
  | "mixed"
  | "none";

export interface ToolIntegrationDependencyFieldAvailability {
  field_id: string;
  required: boolean;
  configured: boolean;
  source: Exclude<ToolIntegrationAvailabilitySource, "mixed">;
}

export interface ToolIntegrationDependencyAvailability {
  provider_id: string | null;
  display_name?: string | null;
  required: boolean;
  visibility: "catalog" | "runtime";
  capability: string | null;
  configured: boolean;
  available: boolean;
  source: ToolIntegrationAvailabilitySource;
  missing_fields: string[];
  missing_capabilities: string[];
  fields: ToolIntegrationDependencyFieldAvailability[];
  reason_code: string | null;
  reason: string | null;
}

export interface ToolIntegrationAvailability {
  tool_name: string;
  available: boolean;
  missing_required_provider_ids: string[];
  dependencies: ToolIntegrationDependencyAvailability[];
}

export function parseToolIntegrationAvailability(
  raw: Record<string, unknown>,
): ToolIntegrationAvailability {
  raw = { missing_required_provider_ids: [], dependencies: [], ...raw };
  return {
    tool_name: requireExactStringField(raw, "tool_name"),
    available: requireBooleanField(raw, "available"),
    missing_required_provider_ids: requireStringArrayField(raw, "missing_required_provider_ids"),
    dependencies: requireRecordArrayField(raw, "dependencies").map(
      parseToolIntegrationDependencyAvailability,
    ),
  };
}

export function parseToolIntegrationDependencyAvailability(
  raw: Record<string, unknown>,
): ToolIntegrationDependencyAvailability {
  raw = { capability: null, missing_fields: [], missing_capabilities: [], fields: [], reason_code: null, reason: null, ...raw };
  return {
    provider_id: requireNullableStringField(raw, "provider_id"),
    ...(raw["display_name"] !== undefined
      ? { display_name: requireNullableStringField(raw, "display_name") }
      : {}),
    required: requireBooleanField(raw, "required"),
    visibility: requireEnumField(raw, "visibility", ["catalog", "runtime"] as const),
    capability: requireNullableStringField(raw, "capability"),
    configured: requireBooleanField(raw, "configured"),
    available: requireBooleanField(raw, "available"),
    source: requireEnumField(raw, "source", [
      "tenant",
      "platform",
      "default",
      "shared",
      "mixed",
      "none",
    ] as const),
    missing_fields: requireStringArrayField(raw, "missing_fields"),
    missing_capabilities: requireStringArrayField(raw, "missing_capabilities"),
    fields: requireRecordArrayField(raw, "fields").map(
      parseToolIntegrationDependencyFieldAvailability,
    ),
    reason_code: requireNullableStringField(raw, "reason_code"),
    reason: requireNullableStringField(raw, "reason"),
  };
}

export function parseToolIntegrationDependencyFieldAvailability(
  raw: Record<string, unknown>,
): ToolIntegrationDependencyFieldAvailability {
  return {
    field_id: requireExactStringField(raw, "field_id"),
    required: requireBooleanField(raw, "required"),
    configured: requireBooleanField(raw, "configured"),
    source: requireEnumField(raw, "source", [
      "tenant",
      "platform",
      "default",
      "shared",
      "none",
    ] as const),
  };
}

export interface IntegrationFieldSpec extends ExtensibleRecord {
  id: string;
  label: string;
  secret: boolean;
  required: boolean;
  placeholder: string | null;
  help: string | null;
  default: string | null;
}

export type IntegrationUnlockedTool = import("@es-agentflow/sdk").IntegrationUnlockedToolResponse;

export type IntegrationSource =
  | "tenant"
  | "platform"
  | "default"
  | "managed_secret"
  | "shared"
  | "none";

export interface IntegrationFieldStatus extends ExtensibleRecord {
  id: string;
  configured: boolean;
  last_four: string | null;
  source: IntegrationSource;
}

export interface IntegrationToolBinding extends ExtensibleRecord {
  tool_name: string;
  agent_name: string | null;
  capability: string | null;
}

export interface IntegrationAgentBinding extends ExtensibleRecord {
  agent_name: string;
  binding_type: string;
  parent_agent_name: string | null;
}

export type IntegrationAvailabilityState = "available" | "not_configured" | "error";

export interface IntegrationAvailability extends ExtensibleRecord {
  configured: boolean;
  state: IntegrationAvailabilityState;
  source: IntegrationSource;
  message: string | null;
}

export type IntegrationProvisioningState = "not_installed" | "enabled" | "disabled" | "partial";

export type IntegrationProvisioning = import("@es-agentflow/sdk").IntegrationProvisioningResponse;

export interface Integration extends ExtensibleRecord {
  id: string;
  kind: "first_party" | "custom_api";
  display_name: string;
  category: string;
  description: string;
  auth_scheme: string;
  credential_mode: string;
  docs_url: string | null;
  capabilities: string[];
  fields: IntegrationFieldSpec[];
  tool_bindings: IntegrationToolBinding[];
  agent_bindings: IntegrationAgentBinding[];
  availability: IntegrationAvailability;
  provisioning: IntegrationProvisioning | null;
  configured: boolean;
  source: IntegrationSource;
  field_status: IntegrationFieldStatus[];
  status: string;
  last_tested_at: Date | null;
  last_test_error: string | null;
  base_url: string | null;
  auth_header_name: string | null;
  auth_query_param: string | null;
  slug: string | null;
  test_method: "GET" | "HEAD";
  test_path: string | null;
  operation_count: number;
  revision: number | null;

  testable: boolean;
  unlocks_tools: IntegrationUnlockedTool[];
}

export interface IntegrationTestResult extends ExtensibleRecord {
  ok: boolean;
  error: string | null;
}

export function parseIntegrationSource(value: unknown): IntegrationSource {
  return value === "tenant" ||
    value === "platform" ||
    value === "default" ||
    value === "managed_secret" ||
    value === "shared"
    ? value
    : "none";
}

export function parseIntegrationAvailabilityState(value: unknown): IntegrationAvailabilityState {
  return value === "available" || value === "error" ? value : "not_configured";
}

export function parseIntegrationProvisioningState(value: unknown): IntegrationProvisioningState {
  return value === "enabled" || value === "disabled" || value === "partial"
    ? value
    : "not_installed";
}

export function parseIntegrationFieldSpec(value: unknown): IntegrationFieldSpec | null {
  const raw = isObject(value) ? asRecord(value, "IntegrationFieldSpec") : null;
  if (!raw) return null;
  const id = optionalString(raw["id"]) ?? "";
  if (!id) return null;
  return {
    ...raw,
    id,
    label: optionalString(raw["label"]) ?? "",
    secret: raw["secret"] === true,
    required: raw["required"] === true,
    placeholder: optionalString(raw["placeholder"]),
    help: optionalString(raw["help"]),
    default: raw["default"] === undefined ? null : requireNullableStringField(raw, "default"),
  };
}

export function parseIntegrationFieldStatus(value: unknown): IntegrationFieldStatus | null {
  const raw = isObject(value) ? asRecord(value, "IntegrationFieldStatus") : null;
  if (!raw) return null;
  const id = optionalString(raw["id"]) ?? "";
  if (!id) return null;
  return {
    ...raw,
    id,
    configured: raw["configured"] === true,
    last_four: optionalString(raw["last_four"]),
    source: parseIntegrationSource(raw["source"]),
  };
}

export function parseIntegrationToolBinding(value: unknown): IntegrationToolBinding | null {
  const raw = isObject(value) ? asRecord(value, "IntegrationToolBinding") : null;
  if (!raw) return null;
  const tool_name = optionalString(raw["tool_name"]) ?? "";
  if (!tool_name) return null;
  return {
    ...raw,
    tool_name,
    agent_name: optionalString(raw["agent_name"]),
    capability: optionalString(raw["capability"]),
  };
}

export function parseIntegrationAgentBinding(value: unknown): IntegrationAgentBinding | null {
  const raw = isObject(value) ? asRecord(value, "IntegrationAgentBinding") : null;
  if (!raw) return null;
  const agent_name = optionalString(raw["agent_name"]) ?? "";
  if (!agent_name) return null;
  return {
    ...raw,
    agent_name,
    binding_type: optionalString(raw["binding_type"]) ?? "",
    parent_agent_name: optionalString(raw["parent_agent_name"]),
  };
}

export function parseIntegrationAvailability(value: unknown): IntegrationAvailability {
  const raw = isObject(value) ? asRecord(value, "IntegrationAvailability") : {};
  return {
    ...raw,
    configured: raw["configured"] === true,
    state: parseIntegrationAvailabilityState(raw["state"]),
    source: parseIntegrationSource(raw["source"]),
    message: optionalString(raw["message"]),
  };
}

export function parseIntegrationProvisioning(value: unknown): IntegrationProvisioning | null {
  if (!isObject(value)) return null;
  const raw = asRecord(value, "IntegrationProvisioning");
  return {
    ...raw,
    state: parseIntegrationProvisioningState(raw["state"]),
    installed: raw["installed"] === true,
    enabled: raw["enabled"] === true,
    disabled: raw["disabled"] === true,
    enabled_tool_names: stringArray(raw["enabled_tool_names"]),
    disabled_tool_names: stringArray(raw["disabled_tool_names"]),
    missing_tool_names: stringArray(raw["missing_tool_names"]),
    enabled_agent_names: stringArray(raw["enabled_agent_names"]),
    disabled_agent_names: stringArray(raw["disabled_agent_names"]),
    missing_agent_names: stringArray(raw["missing_agent_names"]),
  };
}

export function parseIntegration(value: unknown): Integration | null {
  const raw = isObject(value) ? asRecord(value, "Integration") : null;
  if (!raw) return null;
  const id = optionalString(raw["id"]) ?? "";
  if (!id) return null;
  return {
    ...raw,
    id,
    kind: raw["kind"] === "custom_api" ? "custom_api" : "first_party",
    display_name: optionalString(raw["display_name"]) ?? "",
    category: optionalString(raw["category"]) ?? "",
    description: optionalString(raw["description"]) ?? "",
    auth_scheme: optionalString(raw["auth_scheme"]) ?? "",
    credential_mode: optionalString(raw["credential_mode"]) ?? "",
    docs_url: optionalString(raw["docs_url"]),
    capabilities: stringArray(raw["capabilities"]),
    fields: asRecordArray(raw["fields"])
      .map(parseIntegrationFieldSpec)
      .filter((f): f is IntegrationFieldSpec => f !== null),
    tool_bindings: asRecordArray(raw["tool_bindings"])
      .map(parseIntegrationToolBinding)
      .filter((binding): binding is IntegrationToolBinding => binding !== null),
    agent_bindings: asRecordArray(raw["agent_bindings"])
      .map(parseIntegrationAgentBinding)
      .filter((binding): binding is IntegrationAgentBinding => binding !== null),
    availability: parseIntegrationAvailability(raw["availability"]),
    provisioning: parseIntegrationProvisioning(raw["provisioning"]),
    configured: raw["configured"] === true,
    source: parseIntegrationSource(raw["source"]),
    field_status: asRecordArray(raw["field_status"])
      .map(parseIntegrationFieldStatus)
      .filter((f): f is IntegrationFieldStatus => f !== null),
    status: optionalString(raw["status"]) ?? "",
    last_tested_at: dateOrNull(raw["last_tested_at"]),
    last_test_error: optionalString(raw["last_test_error"]),
    base_url: optionalString(raw["base_url"]),
    auth_header_name: optionalString(raw["auth_header_name"]),
    auth_query_param: optionalString(raw["auth_query_param"]),
    slug: optionalString(raw["slug"]),
    test_method:
      raw["test_method"] === undefined
        ? "GET"
        : requireEnumField(raw, "test_method", ["GET", "HEAD"]),
    test_path: optionalString(raw["test_path"]),
    operation_count:
      raw["operation_count"] === undefined ? 0 : requireIntegerField(raw, "operation_count", 0),
    revision: nullableIntegerField(raw, "revision", 1),
    testable: requireBooleanField(raw, "testable"),
    unlocks_tools: requireRecordArrayField(raw, "unlocks_tools").map((tool) => ({
      tool_name: requireString(tool, "tool_name"),
      display_name: requireString(tool, "display_name"),
    })),
  };
}

export function parseIntegrationTestResult(value: unknown): IntegrationTestResult {
  const raw = isObject(value) ? asRecord(value, "IntegrationTestResult") : {};
  return {
    ...raw,
    ok: raw["ok"] === true,
    error: optionalString(raw["error"]),
  };
}
