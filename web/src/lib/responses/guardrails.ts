import { type CatalogResourceSource, parseJsonObject, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableDateField, requireNullableStringField, requireRecordArrayField, requireRecordField, requireStringArrayField, RESOURCE_SOURCES } from "./fields.ts";
import { parseResourceAgentRef, type ResourceAgentRef } from "./agents.ts";
import { asRecord, type JsonValue, requireString } from "./types.ts";

export type GuardrailCadence = "every_turn" | "first_message";

export type GuardrailStage = "prompt" | "response";

export type GuardrailExecutionMode = "blocking" | "background";

export type GuardrailEvaluatorType = "llm" | "deterministic";

export type GuardrailResponseViolationAction = "correct" | "replace";

export interface GuardrailSummary {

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
  stage: GuardrailStage;
  execution_mode: GuardrailExecutionMode;
  evaluator_type: GuardrailEvaluatorType;

  model: string | null;
  cadence: GuardrailCadence;

  check_every_n_messages: number;
  on_violation: GuardrailResponseViolationAction;

  customized: boolean;

  can_delete: boolean;
}

export interface GuardrailDetail extends GuardrailSummary {
  policy: string | null;
  default_policy: string | null;
  replacement_message: string;
  default_replacement_message: string;
  default_model: string | null;
  default_cadence: GuardrailCadence;
  default_check_every_n_messages: number;
  default_on_violation: GuardrailResponseViolationAction;
  config: Record<string, JsonValue>;
  default_config: Record<string, JsonValue>;
  config_schema: Record<string, JsonValue>;

  available_models: string[];
}

export type GuardrailAssignment = import("@es-agentflow/sdk").GuardrailAssignment;

export interface AgentGuardrail extends GuardrailSummary {
  assignment: GuardrailAssignment;
}

export const GUARDRAIL_CADENCES = ["every_turn", "first_message"] as const;

export const GUARDRAIL_RESPONSE_VIOLATION_ACTIONS = ["correct", "replace"] as const;

export function parseGuardrailSummary(value: unknown): GuardrailSummary {
  const raw = asRecord(value, "GuardrailSummary");
  return {
    id: requireString(raw, "id"),
    name: requireExactStringField(raw, "name"),
    description: requireExactStringField(raw, "description"),
    source: requireEnumField(raw, "source", RESOURCE_SOURCES),
    available: requireBooleanField(raw, "available"),
    editable: requireBooleanField(raw, "editable"),
    default_for_new_agent: requireBooleanField(raw, "default_for_new_agent"),
    agents: requireRecordArrayField(raw, "agents").map(parseResourceAgentRef),
    created_at: requireNullableDateField(raw, "created_at"),
    updated_at: requireNullableDateField(raw, "updated_at"),
    stage: requireEnumField(raw, "stage", ["prompt", "response"] as const),
    execution_mode: requireEnumField(raw, "execution_mode", ["blocking", "background"] as const),
    evaluator_type: requireEnumField(raw, "evaluator_type", ["llm", "deterministic"] as const),
    model: requireNullableStringField(raw, "model"),
    cadence: requireEnumField(raw, "cadence", GUARDRAIL_CADENCES),
    check_every_n_messages: requireIntegerField(raw, "check_every_n_messages", 1),
    on_violation: requireEnumField(raw, "on_violation", GUARDRAIL_RESPONSE_VIOLATION_ACTIONS),
    customized: requireBooleanField(raw, "customized"),
    can_delete: requireBooleanField(raw, "can_delete"),
  };
}

export function parseGuardrailDetail(value: unknown): GuardrailDetail {
  const raw = asRecord(value, "GuardrailDetail");
  return {
    ...parseGuardrailSummary(raw),
    policy: requireNullableStringField(raw, "policy"),
    default_policy: requireNullableStringField(raw, "default_policy"),
    replacement_message: requireExactStringField(raw, "replacement_message"),
    default_replacement_message: requireExactStringField(raw, "default_replacement_message"),
    default_model: requireNullableStringField(raw, "default_model"),
    default_cadence: requireEnumField(raw, "default_cadence", GUARDRAIL_CADENCES),
    default_check_every_n_messages: requireIntegerField(raw, "default_check_every_n_messages", 1),
    default_on_violation: requireEnumField(
      raw,
      "default_on_violation",
      GUARDRAIL_RESPONSE_VIOLATION_ACTIONS,
    ),
    config: parseJsonObject(requireRecordField(raw, "config"), "config"),
    default_config: parseJsonObject(requireRecordField(raw, "default_config"), "default_config"),
    config_schema: parseJsonObject(requireRecordField(raw, "config_schema"), "config_schema"),
    available_models: requireStringArrayField(raw, "available_models"),
  };
}

export function parseGuardrailAssignment(value: unknown): GuardrailAssignment {
  const raw = asRecord(value, "GuardrailAssignment");
  return {
    instance_id: requireString(raw, "instance_id"),
    policy: requireNullableStringField(raw, "policy"),
    replacement_message: requireExactStringField(raw, "replacement_message"),
    model: requireNullableStringField(raw, "model"),
    config: parseJsonObject(requireRecordField(raw, "config"), "config"),
    cadence: requireEnumField(raw, "cadence", GUARDRAIL_CADENCES),
    check_every_n_messages: requireIntegerField(raw, "check_every_n_messages", 1),
    on_violation: requireEnumField(raw, "on_violation", GUARDRAIL_RESPONSE_VIOLATION_ACTIONS),
    customized: requireBooleanField(raw, "customized"),
  };
}

export function parseAgentGuardrail(value: unknown): AgentGuardrail {
  const raw = asRecord(value, "AgentGuardrail");
  return {
    ...parseGuardrailSummary(raw),
    assignment: parseGuardrailAssignment(raw["assignment"]),
  };
}
