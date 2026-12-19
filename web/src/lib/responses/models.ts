import { alias, asRecord, asRecordArray, type ExtensibleRecord, isRecord, objectDefault, optionalBoolean, optionalNumber, optionalString, requireString, stringArray } from "./types.ts";
import { modelPricingMode, type ModelPricingMode, nullableModelPricingMode } from "./usage.ts";
import { assertOnlyKeys, isObject, presentField, requireAliasString, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireKeys, requireNonEmptyString, requireNullableNumberField, requireNullableRecord, requireNullableStringField, requireStringArrayField } from "./fields.ts";

export const REASONING_EFFORTS = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const;

export type ReasoningEffort = (typeof REASONING_EFFORTS)[number];

export const REASONING_MODES = ["omitted", "enabled", "disabled", "effort", "budget"] as const;

export type ReasoningMode = (typeof REASONING_MODES)[number];

export type ReasoningConfig = import("@es-agentflow/sdk").ReasoningConfig;

export type JsonObjectResponseFormat = import("@es-agentflow/sdk").JsonObjectResponseFormat;

export type JsonSchemaResponseFormat = import("@es-agentflow/sdk").JsonSchemaResponseFormat;

export type ResponseFormat = JsonObjectResponseFormat | JsonSchemaResponseFormat;

export interface AgentLlmConfig {
  model?: string;
  temperature?: number;
  max_tokens?: number;
  reasoning?: ReasoningConfig;
  include_reasoning?: boolean;
  top_p?: number;
  frequency_penalty?: number;
  presence_penalty?: number;
  response_format?: ResponseFormat;
}

export type ResettableAgentLlmConfigKey = Exclude<keyof AgentLlmConfig, "model">;

export type AgentLlmConfigUpdate = Pick<AgentLlmConfig, "model"> & {
  [Key in ResettableAgentLlmConfigKey]?: AgentLlmConfig[Key] | null;
};

export const RETRIEVAL_MODES = ["automatic", "tool_calls", "both"] as const;

export type RetrievalMode = (typeof RETRIEVAL_MODES)[number];

export function parseRetrievalMode(value: unknown): RetrievalMode {
  if (typeof value !== "string" || !RETRIEVAL_MODES.includes(value as RetrievalMode)) {
    throw new TypeError("retrieval_mode must be automatic, tool_calls, or both");
  }
  return value as RetrievalMode;
}

export interface ResolvedLlmConfig {
  model: string | null;
  temperature: number | null;
  top_p: number | null;
  frequency_penalty: number | null;
  presence_penalty: number | null;

  max_tokens: number | null;
  reasoning: Record<string, unknown> | null;

  reflection_model?: string | null;
}

export interface ModelCapabilities extends ExtensibleRecord {
  context_window: number | null;
  supports_vision: boolean;
  supports_streaming: boolean;
  supports_tools: boolean | null;
  supports_reasoning: boolean;
  supports_text_verbosity: boolean;
  reasoning: Record<string, unknown> | null;

  supports_json_object_response_format?: boolean;
  supports_json_schema_response_format: boolean;
  supported_sampling_parameters: string[];

  supports_sampling_parameters: boolean;

  supports_top_p: boolean;
}

export interface ModelInfo extends ExtensibleRecord {
  id: string;
  name: string | null;
  provider: string | null;
  description: string | null;
  capabilities: ModelCapabilities;
  supported_reasoning_efforts: string[] | null;
  default_reasoning_effort: string | null;
  supported_text_verbosity: string[] | null;
  assigned_helpers: string[];
  available: boolean;
  availability_reason: string | null;
  pricing_mode: ModelPricingMode | null;
  provider_accessible: boolean | null;
  provider_access_reason: string | null;
  byo_allowed: boolean;
  cost_per_1k_tokens: Record<string, number | null> | null;
  cost_per_1k_tokens_exact: Record<string, string | null> | null;
  max_tokens: number | null;
  released_at: string;
}

export interface LLMProviderConfiguration extends ExtensibleRecord {
  uuid: string;
  provider: string;

  provider_type: string;
  has_custom_key: boolean;
  model_preferences: Record<string, unknown> | null;
  allowed_models: string[];
  key_last_four: string | null;

  auth_mode?: string | null;

  aws_region?: string | null;
  is_active: boolean;
}

export type SamplingConstraints = Record<string, Record<string, string | boolean | null>>;

export interface ModelCapabilityContract {
  capability_contract_version?: number;
  decision_question_types?: string[];
  supports_json_schema_response_format: boolean;
  supported_sampling_parameters: string[];
  sampling_constraints: SamplingConstraints;
  supported_text_verbosity?: string[] | null;
  image_generation?: ImageGenerationCapabilities | null;
}

export function parseModelCapabilityContract(raw: Record<string, unknown>): ModelCapabilityContract {
  const constraints = asRecord(raw["sampling_constraints"], "sampling_constraints");
  for (const [parameter, bounds] of Object.entries(constraints)) {
    const row = asRecord(bounds, "sampling_constraints." + parameter);
    if (
      Object.values(row).some(
        (value) => value !== null && typeof value !== "string" && typeof value !== "boolean",
      )
    )
      throw new TypeError("Invalid sampling constraints for " + parameter);
  }
  return {
    ...(raw["decision_question_types"] !== undefined
      ? { decision_question_types: requireStringArrayField(raw, "decision_question_types") }
      : {}),
    supports_json_schema_response_format: requireBooleanField(
      raw,
      "supports_json_schema_response_format",
    ),
    supported_sampling_parameters: requireStringArrayField(raw, "supported_sampling_parameters"),
    sampling_constraints: constraints as SamplingConstraints,
    ...(raw["capability_contract_version"] !== undefined
      ? { capability_contract_version: requireIntegerField(raw, "capability_contract_version") }
      : {}),
    ...(raw["supported_text_verbosity"] !== undefined
      ? {
          supported_text_verbosity:
            raw["supported_text_verbosity"] === null
              ? null
              : requireStringArrayField(raw, "supported_text_verbosity"),
        }
      : {}),
    ...(raw["image_generation"] !== undefined
      ? {
          image_generation:
            raw["image_generation"] === null
              ? null
              : parseImageGenerationCapabilities(raw["image_generation"]),
        }
      : {}),
  };
}

export interface LLMModelOption extends ExtensibleRecord, ModelCapabilityContract {
  id: string;
  provider: string;
  name: string;
  category: string;
  catalog_source: string | null;
  supports_vision: boolean;
  supports_tools: boolean;
  cost_per_1k_tokens: Record<string, number | null> | null;
  cost_per_1k_tokens_exact: Record<string, string | null> | null;
  long_context_token_threshold: number | null;
  long_context_cost_per_1k_tokens: Record<string, number | null> | null;
  long_context_cost_per_1k_tokens_exact: Record<string, string | null> | null;
  context_window: number | null;
  max_tokens: number | null;
  supported_reasoning_efforts: string[] | null;
  pricing_mode: ModelPricingMode;
  available: boolean;
  availability_reason: string | null;
  provider_accessible: boolean | null;
  provider_access_reason: string | null;
  rate_card_id: string | null;
  rate_card_source: string | null;
  rate_card_source_version: string | null;
  rate_card_effective_from: string | null;
  rate_card_entries: Record<string, unknown>[] | null;
  reasoning: Record<string, unknown> | null;
}

export interface LLMKeyTestResult extends ExtensibleRecord {
  valid: boolean;
  error: string | null;
  tested_models: string[];
}

export function parseResolvedLlmConfig(value: unknown): ResolvedLlmConfig {
  const raw = asRecord(value, "ResolvedLlmConfig");
  const keys = [
    "model",
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "max_tokens",
    "reasoning",
  ] as const;
  assertOnlyKeys(raw, [...keys, "reflection_model"], "ResolvedLlmConfig");
  requireKeys(raw, keys, "ResolvedLlmConfig");
  const model = requireNullableStringField(raw, "model");
  if (model === null && raw["max_tokens"] !== null) {
    throw new TypeError(
      "ResolvedLlmConfig.max_tokens must be null when no model can run the agent",
    );
  }
  return {
    model,
    temperature: requireNullableNumberField(raw, "temperature"),
    top_p: requireNullableNumberField(raw, "top_p"),
    frequency_penalty: requireNullableNumberField(raw, "frequency_penalty"),
    presence_penalty: requireNullableNumberField(raw, "presence_penalty"),
    max_tokens: model === null ? null : requireIntegerField(raw, "max_tokens", 1),
    reasoning: requireNullableRecord(raw, "reasoning"),
    ...presentField(raw, "reflection_model", requireNullableStringField),
  };
}

export function parseAgentLlmConfig(value: unknown): AgentLlmConfig {
  const raw = asRecord(value, "llm_config");
  assertOnlyKeys(
    raw,
    [
      "model",
      "temperature",
      "max_tokens",
      "reasoning",
      "include_reasoning",
      "top_p",
      "frequency_penalty",
      "presence_penalty",
      "response_format",
    ],
    "llm_config",
  );
  const result: AgentLlmConfig = {};
  if ("model" in raw) result.model = requireNonEmptyString(raw["model"], "llm_config.model");
  if ("temperature" in raw) {
    result.temperature = requireFiniteNumber(raw["temperature"], "llm_config.temperature");
  }
  if ("max_tokens" in raw) {
    const maxTokens = raw["max_tokens"];
    if (!Number.isInteger(maxTokens) || (maxTokens as number) < 1) {
      throw new TypeError("llm_config.max_tokens must be a positive integer");
    }
    result.max_tokens = maxTokens as number;
  }
  if ("reasoning" in raw) {
    result.reasoning = parseReasoningConfig(raw["reasoning"]);
  }
  if ("include_reasoning" in raw) {
    result.include_reasoning = requireBooleanField(raw, "include_reasoning");
  }
  const topP = optionalBoundedNumber(raw, "top_p", 0, 1);
  const frequencyPenalty = optionalBoundedNumber(raw, "frequency_penalty", -2, 2);
  const presencePenalty = optionalBoundedNumber(raw, "presence_penalty", -2, 2);
  if (topP !== undefined) result.top_p = topP;
  if (frequencyPenalty !== undefined) result.frequency_penalty = frequencyPenalty;
  if (presencePenalty !== undefined) result.presence_penalty = presencePenalty;
  if ("response_format" in raw) {
    result.response_format = parseResponseFormat(
      raw["response_format"],
      "llm_config.response_format",
    );
  }
  return result;
}

export function parseAgentLlmConfigUpdate(value: unknown): AgentLlmConfigUpdate {
  const raw = asRecord(value, "llm_config");
  if (raw["model"] === null) {
    throw new TypeError("llm_config.model cannot be null");
  }
  parseAgentLlmConfig(Object.fromEntries(Object.entries(raw).filter(([, item]) => item !== null)));
  return raw as AgentLlmConfigUpdate;
}

export function parseResponseFormat(value: unknown, label = "response_format"): ResponseFormat {
  const raw = asRecord(value, label);
  if (raw["type"] === "json_object") {
    if (Object.keys(raw).length !== 1) {
      throw new TypeError(`${label} for json_object must contain exactly type`);
    }
    return raw as unknown as JsonObjectResponseFormat;
  }
  if (raw["type"] !== "json_schema") {
    throw new TypeError(`${label}.type must be json_object or json_schema`);
  }
  if (Object.keys(raw).length !== 2 || !Object.hasOwn(raw, "json_schema")) {
    throw new TypeError(`${label} for json_schema must contain exactly type and json_schema`);
  }
  const definition = asRecord(raw["json_schema"], `${label}.json_schema`);
  assertOnlyKeys(definition, ["name", "strict", "schema"], `${label}.json_schema`);
  const name = definition["name"];
  if (typeof name !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(name)) {
    throw new TypeError(
      `${label}.json_schema.name must be 1-64 letters, numbers, underscores, or hyphens`,
    );
  }
  if (definition["strict"] !== true) {
    throw new TypeError(`${label}.json_schema.strict must be true`);
  }
  asRecord(definition["schema"], `${label}.json_schema.schema`);
  return raw as unknown as JsonSchemaResponseFormat;
}

export function requireFiniteNumber(value: unknown, label: string): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`${label} must be a finite number`);
  }
  return value;
}

export function optionalBoundedNumber(
  raw: Record<string, unknown>,
  key: string,
  minimum: number,
  maximum: number,
): number | undefined {
  if (!(key in raw)) return undefined;
  const value = requireFiniteNumber(raw[key], `llm_config.${key}`);
  if (value < minimum || value > maximum) {
    throw new TypeError(`llm_config.${key} must be between ${minimum} and ${maximum}`);
  }
  return value;
}

export function parseReasoningConfig(value: unknown): ReasoningConfig {
  const raw = asRecord(value, "ReasoningConfig");
  const mode =
    raw["mode"] === undefined ? "omitted" : requireEnumField(raw, "mode", REASONING_MODES);
  const effort =
    raw["effort"] === null || raw["effort"] === undefined
      ? null
      : requireEnumField(raw, "effort", REASONING_EFFORTS);
  const reasoningBudgetTokens =
    raw["reasoning_budget_tokens"] === null || raw["reasoning_budget_tokens"] === undefined
      ? null
      : requireIntegerField(raw, "reasoning_budget_tokens", 1);
  return {
    mode,
    effort,
    reasoning_budget_tokens: reasoningBudgetTokens,
  };
}

export function parseModelInfo(value: unknown): ModelInfo {
  const raw = asRecord(value, "ModelInfo");
  const capabilitiesRaw = asRecord(raw["capabilities"], "ModelInfo.capabilities");
  return {
    ...withoutKeys(raw, [
      "id",
      "name",
      "provider",
      "description",
      "capabilities",
      "supported_reasoning_efforts",
      "supportedReasoningEfforts",
      "default_reasoning_effort",
      "defaultReasoningEffort",
      "supported_text_verbosity",
      "supportedTextVerbosity",
      "assigned_helpers",
      "assignedHelpers",
      "available",
      "availability_reason",
      "availabilityReason",
      "pricing_mode",
      "pricingMode",
      "provider_accessible",
      "providerAccessible",
      "provider_access_reason",
      "providerAccessReason",
      "byo_allowed",
      "byoAllowed",
      "cost_per_1k_tokens",
      "costPer1kTokens",
      "cost_per_1k_tokens_exact",
      "costPer1kTokensExact",
      "max_tokens",
      "maxTokens",
      "released_at",
      "releasedAt",
    ]),
    id: requireString(raw, "id"),
    name: optionalNullableStringAlias(raw, ["name"], "name"),
    provider: optionalNullableStringAlias(raw, ["provider"], "provider"),
    description: optionalNullableStringAlias(raw, ["description"], "description"),
    capabilities: parseModelCapabilities(capabilitiesRaw),
    supported_reasoning_efforts: requireNullableStringArrayAlias(
      raw,
      ["supported_reasoning_efforts", "supportedReasoningEfforts"],
      "supported_reasoning_efforts",
    ),
    default_reasoning_effort: requireNullableStringAlias(
      raw,
      ["default_reasoning_effort", "defaultReasoningEffort"],
      "default_reasoning_effort",
    ),
    supported_text_verbosity: requireNullableStringArrayAlias(
      raw,
      ["supported_text_verbosity", "supportedTextVerbosity"],
      "supported_text_verbosity",
    ),
    assigned_helpers: requireStringArrayAlias(
      raw,
      ["assigned_helpers", "assignedHelpers"],
      "assigned_helpers",
    ),
    available: optionalBooleanAliasDefault(raw, ["available"], "available", true),
    availability_reason: optionalNullableStringAlias(
      raw,
      ["availability_reason", "availabilityReason"],
      "availability_reason",
    ),
    pricing_mode: nullableModelPricingMode(alias(raw, ["pricing_mode", "pricingMode"])),
    provider_accessible: optionalNullableBooleanAlias(
      raw,
      ["provider_accessible", "providerAccessible"],
      "provider_accessible",
    ),
    provider_access_reason: optionalNullableStringAlias(
      raw,
      ["provider_access_reason", "providerAccessReason"],
      "provider_access_reason",
    ),
    byo_allowed: requireBooleanAlias(raw, ["byo_allowed", "byoAllowed"], "byo_allowed"),
    cost_per_1k_tokens: requireNullableNumberValueRecordAlias(
      raw,
      ["cost_per_1k_tokens", "costPer1kTokens"],
      "cost_per_1k_tokens",
      true,
    ),
    cost_per_1k_tokens_exact: requireNullableStringValueRecordAlias(
      raw,
      ["cost_per_1k_tokens_exact", "costPer1kTokensExact"],
      "cost_per_1k_tokens_exact",
      true,
    ),
    max_tokens: requireNullableNumberAlias(raw, ["max_tokens", "maxTokens"], "max_tokens", true),
    released_at: requireAliasString(raw, ["released_at", "releasedAt"], "released_at"),
  };
}

export function parseModelCapabilities(raw: Record<string, unknown>): ModelCapabilities {
  const supportedSamplingParameters = parseSupportedSamplingParameters(raw);
  return {
    ...withoutKeys(raw, [
      "context_window",
      "contextWindow",
      "supports_vision",
      "supportsVision",
      "supports_streaming",
      "supportsStreaming",
      "supports_tools",
      "supportsTools",
      "supports_reasoning",
      "supportsReasoning",
      "supports_text_verbosity",
      "supportsTextVerbosity",
      "reasoning",
      "supports_json_object_response_format",
      "supportsJsonObjectResponseFormat",
      "supports_json_schema_response_format",
      "supportsJsonSchemaResponseFormat",
      "supported_sampling_parameters",
      "supportedSamplingParameters",
      "supports_sampling_parameters",
      "supportsSamplingParameters",
      "supports_top_p",
      "supportsTopP",
    ]),
    context_window: requireNullableNumberAlias(raw, ["context_window", "contextWindow"], "context_window"),
    supports_vision: requireBooleanAlias(
      raw,
      ["supports_vision", "supportsVision"],
      "supports_vision",
    ),
    supports_streaming: requireBooleanAlias(
      raw,
      ["supports_streaming", "supportsStreaming"],
      "supports_streaming",
    ),
    supports_tools: alias(raw, ["supports_tools", "supportsTools"]) === null ? null : requireBooleanAlias(raw, ["supports_tools", "supportsTools"], "supports_tools"),
    supports_reasoning: requireBooleanAlias(
      raw,
      ["supports_reasoning", "supportsReasoning"],
      "supports_reasoning",
    ),
    supports_text_verbosity: requireBooleanAlias(
      raw,
      ["supports_text_verbosity", "supportsTextVerbosity"],
      "supports_text_verbosity",
    ),
    reasoning:
      raw["reasoning"] === undefined || raw["reasoning"] === null
        ? null
        : asRecord(raw["reasoning"], "ModelInfo.capabilities.reasoning"),
    supports_json_object_response_format:
      alias(raw, ["supports_json_object_response_format", "supportsJsonObjectResponseFormat"]) ===
      undefined
        ? false
        : requireBooleanAlias(
            raw,
            ["supports_json_object_response_format", "supportsJsonObjectResponseFormat"],
            "supports_json_object_response_format",
          ),
    supports_json_schema_response_format: requireBooleanAlias(
      raw,
      ["supports_json_schema_response_format", "supportsJsonSchemaResponseFormat"],
      "supports_json_schema_response_format",
    ),
    supported_sampling_parameters: supportedSamplingParameters,
    supports_sampling_parameters: supportedSamplingParameters.some((name) => name !== "top_p"),
    supports_top_p: supportedSamplingParameters.includes("top_p"),
  };
}

export function parseSupportedSamplingParameters(raw: Record<string, unknown>): string[] {
  const current = alias(raw, ["supported_sampling_parameters", "supportedSamplingParameters"]);
  if (current !== undefined) {
    if (!Array.isArray(current) || current.some((item) => typeof item !== "string")) {
      throw new TypeError("supported_sampling_parameters must be an array of strings");
    }
    return [...(current as string[])];
  }

  const supportsSamplingParameters = requireBooleanAlias(
    raw,
    ["supports_sampling_parameters", "supportsSamplingParameters"],
    "supports_sampling_parameters",
  );
  const supported = supportsSamplingParameters
    ? ["frequency_penalty", "presence_penalty", "temperature"]
    : [];
  if (requireBooleanAlias(raw, ["supports_top_p", "supportsTopP"], "supports_top_p")) {
    supported.push("top_p");
  }
  return supported;
}

export function parseLLMKeyTestResult(value: unknown): LLMKeyTestResult {
  const raw = asRecord(value, "LLMKeyTestResult");
  return {
    ...raw,
    valid: raw["valid"] === true,
    error: optionalString(raw["error"]),
    tested_models: stringArray(raw["tested_models"] ?? raw["testedModels"]),
  };
}

export function withoutKeys(
  record: Record<string, unknown>,
  keys: readonly string[],
): Record<string, unknown> {
  const result = { ...record };
  for (const key of keys) {
    delete result[key];
  }
  return result;
}

export function requireBooleanAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): boolean {
  const value = alias(record, names);
  if (typeof value !== "boolean") {
    throw new TypeError(`${label} must be a boolean`);
  }
  return value;
}

export function optionalBooleanAliasDefault(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  defaultValue: boolean,
): boolean {
  const value = alias(record, names);
  if (value === undefined) return defaultValue;
  if (typeof value !== "boolean") {
    throw new TypeError(`${label} must be a boolean or omitted`);
  }
  return value;
}

export function optionalNullableBooleanAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): boolean | null {
  const value = alias(record, names);
  if (value === undefined || value === null) return null;
  if (typeof value !== "boolean") {
    throw new TypeError(`${label} must be a boolean, null, or omitted`);
  }
  return value;
}

export function requireNumberAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): number {
  const value = alias(record, names);
  if (!Number.isInteger(value) || (value as number) < 0) {
    throw new TypeError(`${label} must be a non-negative integer`);
  }
  return value as number;
}

export function requireNullableStringAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string | null {
  const value = alias(record, names);
  if (value === null) return null;
  if (typeof value !== "string") {
    throw new TypeError(`${label} must be a string or null`);
  }
  return value;
}

export function optionalNullableStringAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string | null {
  const value = alias(record, names);
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") {
    throw new TypeError(`${label} must be a string, null, or omitted`);
  }
  return value;
}

export function requireNullableStringArrayAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string[] | null {
  const value = alias(record, names);
  if (value === null) return null;
  if (!Array.isArray(value)) {
    throw new TypeError(`${label} must be an array of strings or null`);
  }
  const result: string[] = [];
  for (const item of value as unknown[]) {
    if (typeof item !== "string") {
      throw new TypeError(`${label} must be an array of strings or null`);
    }
    result.push(item);
  }
  return result;
}

export function requireStringArrayAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string[] {
  const value = alias(record, names);
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string")) {
    throw new TypeError(`${label} must be an array of strings`);
  }
  return [...(value as string[])];
}

export function requireNullableNumberAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  allowMissing = false,
): number | null {
  const value = alias(record, names);
  if ((value === undefined && allowMissing) || value === null) return null;
  if (!Number.isInteger(value) || (value as number) < 0) {
    throw new TypeError(`${label} must be a non-negative integer or null`);
  }
  return value as number;
}

export function requireNullableNumberValueRecordAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  allowMissing = false,
): Record<string, number | null> | null {
  const value = alias(record, names);
  if ((value === undefined && allowMissing) || value === null) return null;
  if (
    !isRecord(value) ||
    Object.values(value).some(
      (item) => item !== null && (typeof item !== "number" || !Number.isFinite(item)),
    )
  ) {
    throw new TypeError(`${label} must be a finite-number-or-null record or null`);
  }
  return value as Record<string, number | null>;
}

export function requireNullableStringValueRecordAlias(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
  allowMissing = false,
): Record<string, string | null> | null {
  const value = alias(record, names);
  if ((value === undefined && allowMissing) || value === null) return null;
  if (
    !isRecord(value) ||
    Object.values(value).some((item) => item !== null && typeof item !== "string")
  ) {
    throw new TypeError(`${label} must be a string-or-null record or null`);
  }
  return value as Record<string, string | null>;
}

export function nullableStringRecord(value: unknown): Record<string, string | null> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {};
  }
  return Object.fromEntries(
    Object.entries(value).filter(
      (entry): entry is [string, string | null] =>
        typeof entry[1] === "string" || entry[1] === null,
    ),
  );
}

export function nullableStringRecordOrNull(value: unknown): Record<string, string | null> | null {
  if (value === undefined || value === null) return null;
  return nullableStringRecord(value);
}

export function nullableNumberRecordOrNull(value: unknown): Record<string, number | null> | null {
  if (value === undefined || value === null) return null;
  if (!isRecord(value)) return {};
  return Object.fromEntries(
    Object.entries(value).filter(
      (entry): entry is [string, number | null] =>
        entry[1] === null || (typeof entry[1] === "number" && Number.isFinite(entry[1])),
    ),
  );
}

export interface LlmProviderOption extends ExtensibleRecord {
  provider: string;
  provider_type: string;
  display_name: string;
  category: string;
  env_vars: string[];
  description: string;
  platform_configured: boolean;
}

export interface LlmAdminConfiguration extends ExtensibleRecord {
  uuid: string;
  provider: string;
  provider_type: string;
  has_custom_key: boolean;
  allowed_models: string[];
  key_last_four: string | null;
  auth_mode: string | null;
  aws_region: string | null;
  is_active: boolean;
}

export interface LlmAdminConfigurationList extends ExtensibleRecord {
  mode: string;
  default_council_models?: string[];
  configurations: LlmAdminConfiguration[];
  allowed_models: string[];
  enabled_models: string[];
  available_chat_models: string[];
  enabled_embedding_models: string[];
  helper_models: Record<string, string | null>;
  resolved_helper_models: Record<string, string | null>;
  default_model: string | null;
  resolved_default_model: string | null;
  default_reflection_model: string | null;
  resolved_reflection_model: string | null;
  disabled_providers: string[];
  provider_options: LlmProviderOption[];
  available_image_generation_models: string[];
  default_image_generation_model: string | null;

  default_decision_model?: string | null;

  available_decision_models?: string[];
  resolved_image_generation_model: string | null;
}

export interface LlmAdminModelOption extends ExtensibleRecord, ModelCapabilityContract {
  id: string;
  provider: string;
  name: string;
  category: string;
  catalog_source: string | null;
  supports_vision: boolean;
  supports_tools: boolean;
  cost_per_1k_tokens: Record<string, number | null> | null;
  cost_per_1k_tokens_exact: Record<string, string | null> | null;
  long_context_token_threshold: number | null;
  long_context_cost_per_1k_tokens: Record<string, number | null> | null;
  long_context_cost_per_1k_tokens_exact: Record<string, string | null> | null;
  context_window: number | null;
  max_tokens: number | null;
  supported_reasoning_efforts: string[] | null;
  pricing_mode: ModelPricingMode;
  available: boolean;
  availability_reason: string | null;
  provider_accessible: boolean | null;
  provider_access_reason: string | null;
  rate_card_id: string | null;
  rate_card_source: string | null;
  rate_card_source_version: string | null;
  rate_card_effective_from: string | null;
  rate_card_entries: Record<string, unknown>[] | null;
  reasoning: Record<string, unknown> | null;
}

export interface LlmAdminModelOptions extends ExtensibleRecord {
  workspace_model?: string | null;
  agentflow_catalog_models: LlmAdminModelOption[];
  byo_credential_models: LlmAdminModelOption[];
}

export function parseLlmProviderOption(value: unknown): LlmProviderOption | null {
  const raw = isObject(value) ? asRecord(value, "LlmProviderOption") : null;
  if (!raw) return null;
  const provider = optionalString(raw["provider"]) ?? "";
  if (!provider) return null;
  return {
    ...raw,
    provider,
    provider_type: optionalString(raw["provider_type"] ?? raw["providerType"]) ?? "llm",
    display_name: optionalString(raw["display_name"] ?? raw["displayName"]) ?? provider,
    category: optionalString(raw["category"]) ?? "",
    env_vars: stringArray(raw["env_vars"] ?? raw["envVars"]),
    description: optionalString(raw["description"]) ?? "",
    platform_configured: raw["platform_configured"] === true || raw["platformConfigured"] === true,
  };
}

export function parseLlmAdminConfiguration(value: unknown): LlmAdminConfiguration | null {
  const raw = isObject(value) ? asRecord(value, "LlmAdminConfiguration") : null;
  if (!raw) return null;
  const uuid = optionalString(raw["uuid"]) ?? "";
  const provider = optionalString(raw["provider"]) ?? "";
  if (!uuid || !provider) return null;
  return {
    ...raw,
    uuid,
    provider,
    provider_type: optionalString(raw["provider_type"] ?? raw["providerType"]) ?? "llm",
    has_custom_key: raw["has_custom_key"] === true || raw["hasCustomKey"] === true,
    allowed_models: stringArray(raw["allowed_models"] ?? raw["allowedModels"]),
    key_last_four: optionalString(raw["key_last_four"] ?? raw["keyLastFour"]),
    auth_mode: optionalString(raw["auth_mode"] ?? raw["authMode"]),
    aws_region: optionalString(raw["aws_region"] ?? raw["awsRegion"]),
    is_active: raw["is_active"] !== false && raw["isActive"] !== false,
  };
}

export function parseLlmAdminConfigurationList(value: unknown): LlmAdminConfigurationList {
  const raw = isObject(value) ? asRecord(value, "LlmAdminConfigurationList") : {};
  return {
    ...raw,
    ...(raw["default_council_models"] !== undefined
      ? { default_council_models: requireStringArrayField(raw, "default_council_models") }
      : {}),
    mode: optionalString(raw["mode"]) ?? "platform",
    configurations: asRecordArray(raw["configurations"])
      .map(parseLlmAdminConfiguration)
      .filter((c): c is LlmAdminConfiguration => c !== null),
    allowed_models: stringArray(raw["allowed_models"] ?? raw["allowedModels"]),
    enabled_models: stringArray(raw["enabled_models"] ?? raw["enabledModels"]),
    available_chat_models: stringArray(raw["available_chat_models"] ?? raw["availableChatModels"]),
    enabled_embedding_models: stringArray(
      raw["enabled_embedding_models"] ?? raw["enabledEmbeddingModels"],
    ),
    helper_models: nullableStringRecord(raw["helper_models"] ?? raw["helperModels"]),
    resolved_helper_models: requireNullableStringRecordField(raw, "resolved_helper_models"),
    default_model: requireNullableStringField(raw, "default_model"),
    resolved_default_model: requireNullableStringField(raw, "resolved_default_model"),
    default_reflection_model: optionalString(
      raw["default_reflection_model"] ?? raw["defaultReflectionModel"],
    ),
    resolved_reflection_model: optionalString(
      raw["resolved_reflection_model"] ?? raw["resolvedReflectionModel"],
    ),
    disabled_providers: stringArray(raw["disabled_providers"] ?? raw["disabledProviders"]),
    provider_options: asRecordArray(raw["provider_options"] ?? raw["providerOptions"])
      .map(parseLlmProviderOption)
      .filter((o): o is LlmProviderOption => o !== null),

    ...presentField(raw, "default_decision_model", (record, key) =>
      record[key] === null ? null : requireExactStringField(record, key),
    ),
    ...presentField(raw, "available_decision_models", requireStringArrayField),
    available_image_generation_models: requireStringArrayField(
      raw,
      "available_image_generation_models",
    ),
    default_image_generation_model:
      raw["default_image_generation_model"] === null
        ? null
        : requireExactStringField(raw, "default_image_generation_model"),
    resolved_image_generation_model: requireNullableStringField(
      raw,
      "resolved_image_generation_model",
    ),
  };
}

export function parseLlmAdminModelOption(value: unknown): LlmAdminModelOption | null {
  const raw = isObject(value) ? asRecord(value, "LlmAdminModelOption") : null;
  if (!raw) return null;
  const id = optionalString(raw["id"]) ?? "";
  if (!id) return null;
  return {
    ...raw,
    id,
    provider: optionalString(raw["provider"]) ?? "",
    name: optionalString(raw["name"]) ?? id,
    category: optionalString(raw["category"]) ?? "chat",
    catalog_source: optionalString(raw["catalog_source"] ?? raw["catalogSource"]),
    supports_vision: raw["supports_vision"] === true || raw["supportsVision"] === true,
    supports_tools: raw["supports_tools"] === true || raw["supportsTools"] === true,
    cost_per_1k_tokens: nullableNumberRecordOrNull(
      raw["cost_per_1k_tokens"] ?? raw["costPer1kTokens"],
    ),
    cost_per_1k_tokens_exact: nullableStringRecordOrNull(
      raw["cost_per_1k_tokens_exact"] ?? raw["costPer1kTokensExact"],
    ),
    long_context_token_threshold: optionalNumber(
      raw["long_context_token_threshold"] ?? raw["longContextTokenThreshold"],
    ),
    long_context_cost_per_1k_tokens: nullableNumberRecordOrNull(
      raw["long_context_cost_per_1k_tokens"] ?? raw["longContextCostPer1kTokens"],
    ),
    long_context_cost_per_1k_tokens_exact: nullableStringRecordOrNull(
      raw["long_context_cost_per_1k_tokens_exact"] ?? raw["longContextCostPer1kTokensExact"],
    ),
    context_window: optionalNumber(raw["context_window"] ?? raw["contextWindow"]),
    max_tokens: optionalNumber(raw["max_tokens"] ?? raw["maxTokens"]),
    supported_reasoning_efforts:
      raw["supported_reasoning_efforts"] === undefined &&
      raw["supportedReasoningEfforts"] === undefined
        ? null
        : stringArray(raw["supported_reasoning_efforts"] ?? raw["supportedReasoningEfforts"]),
    pricing_mode: modelPricingMode(raw["pricing_mode"]),
    available: requireBooleanField(raw, "available"),
    availability_reason: optionalString(raw["availability_reason"]),
    provider_accessible:
      raw["provider_accessible"] === null
        ? null
        : (optionalBoolean(raw["provider_accessible"]) ?? null),
    provider_access_reason: optionalString(raw["provider_access_reason"]),
    rate_card_id: optionalString(raw["rate_card_id"]),
    rate_card_source: optionalString(raw["rate_card_source"]),
    rate_card_source_version: optionalString(raw["rate_card_source_version"]),
    rate_card_effective_from: optionalString(raw["rate_card_effective_from"]),
    rate_card_entries:
      raw["rate_card_entries"] === null || raw["rate_card_entries"] === undefined
        ? null
        : asRecordArray(raw["rate_card_entries"]),
    reasoning:
      raw["reasoning"] === null || raw["reasoning"] === undefined
        ? null
        : objectDefault(raw["reasoning"]),

    ...parseModelCapabilityContract(raw),
  };
}

export function parseLlmAdminModelOptions(value: unknown): LlmAdminModelOptions {
  const raw = asRecord(value, "LlmAdminModelOptions");
  const parseOptions = (entries: unknown): LlmAdminModelOption[] =>
    asRecordArray(entries)
      .map(parseLlmAdminModelOption)
      .filter((model): model is LlmAdminModelOption => model !== null);
  return {
    ...raw,
    agentflow_catalog_models: parseOptions(
      raw["agentflow_catalog_models"] ?? raw["agentflowCatalogModels"],
    ),
    byo_credential_models: parseOptions(raw["byo_credential_models"] ?? raw["byoCredentialModels"]),
  };
}

export function requireNullableStringRecordField(
  record: Record<string, unknown>,
  key: string,
): Record<string, string | null> {
  const value = asRecord(record[key], key);
  for (const [entryKey, entry] of Object.entries(value)) {
    if (entry !== null && typeof entry !== "string") {
      throw new TypeError(`${key}.${entryKey} must be a string or null`);
    }
  }
  return value as Record<string, string | null>;
}

export type ImageGenerationCapabilities = import("@es-agentflow/sdk").ImageGenerationCapabilities;

export function parseImageGenerationCapabilities(value: unknown): ImageGenerationCapabilities {
  const raw = asRecord(value, "ImageGenerationCapabilities");

  return {
    aspect_ratios: requireStringArrayField(raw, "aspect_ratios"),
    backgrounds: requireStringArrayField(raw, "backgrounds"),
    default_quality: raw["default_quality"] === null ? null : requireString(raw, "default_quality"),
    default_size: requireString(raw, "default_size"),
    image_output_cost_per_1k_tokens: requireString(raw, "image_output_cost_per_1k_tokens"),
    output_formats: requireStringArrayField(raw, "output_formats"),
    pricing_source: requireString(raw, "pricing_source"),
    qualities: requireStringArrayField(raw, "qualities"),
    sizes: requireStringArrayField(raw, "sizes"),
  };
}
