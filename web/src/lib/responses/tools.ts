import { asRecord, type JsonValue } from "./types.ts";
import { parseToolIntegrationAvailability, type ToolIntegrationAvailability } from "./integrations.ts";
import { parseJsonObject, requireBooleanField, requireDateField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableStringField, requireRecordArrayField, requireRecordField, requireStringArrayField } from "./fields.ts";

export type ToolKind = "system" | "mcp_server" | "toolkit" | "custom";

export type ToolCatalogSource = "system" | "custom";

export type ToolAuthMode = "user" | "service" | "internal";

export type ToolRuntimeVisibility = "always" | "goal_mode" | "direct_only";

export interface ToolAgentRef {
  id: string;
  name: string;
}

export const TOOL_SYSTEM_VALUE_NAMES = [
  "current_user_id",
  "current_user_email",
  "current_user_display_name",
  "tenant_id",
  "agent_id",
  "conversation_id",
] as const;

export type ToolSystemValueName = (typeof TOOL_SYSTEM_VALUE_NAMES)[number];

export type LockableArgument = import("@es-agentflow/sdk").LockableArgument;

export interface ToolSummary {
  id: string;
  name: string;
  description: string;
  source: ToolCatalogSource;
  available: boolean;
  editable: boolean;
  default_for_new_agent: boolean;
  agents: ToolAgentRef[];
  created_at: Date | null;
  updated_at: Date | null;
  kind: ToolKind;
  display_name: string;
  group: string | null;
  tags: string[];
  icon: string | null;
  icon_variant: string | null;
  icon_color: string | null;

  approval_required: boolean;

  approval_timeout: number | null;
  revision: number;
  created_by_user_id: string | null;
  mcp_server_id: string | null;
  mcp_server_name: string | null;
  required_for: string[];
  required_tools: string[];
  required_skills: string[];
  required_artifacts: string[];
  available_during: string[];
  integration_dependencies: Record<string, JsonValue>[];
  integration_availability: ToolIntegrationAvailability | null;

  locked_arguments: Record<string, JsonValue>;

  bound_arguments: Record<string, ToolSystemValueName>;

  lockable_arguments: LockableArgument[];
}

export interface ToolDetail extends ToolSummary {
  parameters: Record<string, JsonValue>;
  parameter_type_hints: Record<string, string>;
  examples: Record<string, JsonValue>[];
  animation_type: string | null;
  timeline_source: string | null;
  show_in_timeline: boolean;
  show_in_panel: boolean;
  runtime_visibility: ToolRuntimeVisibility;
  execution_timeout: number | null;
  auth: ToolAuthMode | null;
  supports_async: boolean;
  client_dependencies: string[];
}

export type ToolAssignment = import("@es-agentflow/sdk").ToolAssignment;

export interface AgentToolSummary extends ToolSummary {
  assignment: ToolAssignment;
}

export const TOOL_KINDS = ["system", "mcp_server", "toolkit", "custom"] as const;

export const TOOL_CATALOG_SOURCES = ["system", "custom"] as const;

export const TOOL_AUTH_MODES = ["user", "service", "internal"] as const;

export const TOOL_RUNTIME_VISIBILITIES = ["always", "goal_mode", "direct_only"] as const;

export function toolSummaryFields(raw: Record<string, unknown>): ToolSummary {
  return {
    id: requireExactStringField(raw, "id"),
    name: requireExactStringField(raw, "name"),
    description: requireExactStringField(raw, "description"),
    source: requireEnumField(raw, "source", TOOL_CATALOG_SOURCES),
    available: requireBooleanField(raw, "available"),
    editable: requireBooleanField(raw, "editable"),
    default_for_new_agent: requireBooleanField(raw, "default_for_new_agent"),
    agents: requireRecordArrayField(raw, "agents").map((agent) => ({
      id: requireExactStringField(agent, "id"),
      name: requireExactStringField(agent, "name"),
    })),
    created_at: toolNullableDate(raw, "created_at"),
    updated_at: toolNullableDate(raw, "updated_at"),
    kind: requireEnumField(raw, "kind", TOOL_KINDS),
    display_name: requireExactStringField(raw, "display_name"),
    group: requireNullableStringField(raw, "group"),
    tags: requireStringArrayField(raw, "tags"),
    icon: requireNullableStringField(raw, "icon"),
    icon_variant: requireNullableStringField(raw, "icon_variant"),
    icon_color: requireNullableStringField(raw, "icon_color"),
    approval_required: requireBooleanField(raw, "approval_required"),
    approval_timeout: toolNullableInteger(raw, "approval_timeout"),
    revision: requireIntegerField(raw, "revision", 1),
    created_by_user_id: requireNullableStringField(raw, "created_by_user_id"),
    mcp_server_id: requireNullableStringField(raw, "mcp_server_id"),
    mcp_server_name: requireNullableStringField(raw, "mcp_server_name"),
    required_for: requireStringArrayField(raw, "required_for"),
    required_tools: requireStringArrayField(raw, "required_tools"),
    required_skills: requireStringArrayField(raw, "required_skills"),
    required_artifacts: requireStringArrayField(raw, "required_artifacts"),
    available_during: requireStringArrayField(raw, "available_during"),
    integration_dependencies: requireRecordArrayField(raw, "integration_dependencies").map(
      (dependency, index) => parseJsonObject(dependency, `integration_dependencies[${index}]`),
    ),
    integration_availability:
      raw["integration_availability"] === null
        ? null
        : parseToolIntegrationAvailability(requireRecordField(raw, "integration_availability")),
    locked_arguments: parseJsonObject(
      requireRecordField(raw, "locked_arguments"),
      "locked_arguments",
    ),
    bound_arguments: parseBoundArguments(requireRecordField(raw, "bound_arguments")),
    lockable_arguments: requireRecordArrayField(raw, "lockable_arguments").map(
      parseLockableArgument,
    ),
  };
}

export function parseToolSummary(value: unknown): ToolSummary {
  return toolSummaryFields(asRecord(value, "ToolSummary"));
}

export function parseToolDetail(value: unknown): ToolDetail {
  const raw = asRecord(value, "ToolDetail");
  const parameterTypeHints = requireRecordField(raw, "parameter_type_hints");
  return {
    ...toolSummaryFields(raw),
    parameters: parseJsonObject(requireRecordField(raw, "parameters"), "parameters"),
    parameter_type_hints: Object.fromEntries(
      Object.keys(parameterTypeHints).map((key) => [
        key,
        requireExactStringField(parameterTypeHints, key),
      ]),
    ),
    examples: requireRecordArrayField(raw, "examples").map((example, index) =>
      parseJsonObject(example, `examples[${index}]`),
    ),
    animation_type: requireNullableStringField(raw, "animation_type"),
    timeline_source: requireNullableStringField(raw, "timeline_source"),
    show_in_timeline: requireBooleanField(raw, "show_in_timeline"),
    show_in_panel: requireBooleanField(raw, "show_in_panel"),
    runtime_visibility: requireEnumField(raw, "runtime_visibility", TOOL_RUNTIME_VISIBILITIES),
    execution_timeout: toolNullableNumber(raw, "execution_timeout"),
    auth: raw["auth"] === null ? null : requireEnumField(raw, "auth", TOOL_AUTH_MODES),
    supports_async: requireBooleanField(raw, "supports_async"),
    client_dependencies: requireStringArrayField(raw, "client_dependencies"),
  };
}

export function parseAgentToolSummary(value: unknown): AgentToolSummary {
  const raw = asRecord(value, "AgentToolSummary");
  const assignment = requireRecordField(raw, "assignment");
  return {
    ...toolSummaryFields(raw),
    assignment: {
      approval_required:
        assignment["approval_required"] === null
          ? null
          : requireBooleanField(assignment, "approval_required"),
      approval_timeout: toolNullableInteger(assignment, "approval_timeout"),
      execution_timeout: toolNullableNumber(assignment, "execution_timeout"),
      automatically_attached: requireBooleanField(assignment, "automatically_attached"),
      required_by: requireStringArrayField(assignment, "required_by"),
    },
  };
}

export function parseBoundArguments(raw: Record<string, unknown>): Record<string, ToolSystemValueName> {
  return Object.fromEntries(
    Object.keys(raw).map((argument) => [
      argument,
      requireEnumField(raw, argument, TOOL_SYSTEM_VALUE_NAMES),
    ]),
  );
}

export function parseLockableArgument(raw: Record<string, unknown>): LockableArgument {
  return {
    name: requireExactStringField(raw, "name"),
    kind: requireEnumField(raw, "kind", ["chat_model", "enum"] as const),
    options: raw["options"] === null ? null : requireStringArrayField(raw, "options"),
    nullable: requireBooleanField(raw, "nullable"),
    resolved_default: requireNullableStringField(raw, "resolved_default"),
  };
}

export function toolNullableInteger(record: Record<string, unknown>, key: string): number | null {
  const value = record[key];
  if (value === null) return null;
  if (!Number.isInteger(value)) throw new TypeError(`${key} must be an integer or null`);
  return value as number;
}

export function toolNullableNumber(record: Record<string, unknown>, key: string): number | null {
  const value = record[key];
  if (value === null) return null;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`${key} must be a finite number or null`);
  }
  return value;
}

export function toolNullableDate(record: Record<string, unknown>, key: string): Date | null {
  return record[key] === null ? null : requireDateField(record, key);
}
