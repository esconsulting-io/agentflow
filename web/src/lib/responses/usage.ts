import { type LLMModelOption } from "./models.ts";
import { asRecord, asRecordArray, type ExtensibleRecord, isRecord, optionalString, requireString } from "./types.ts";
import { assertOnlyKeys, nullableStringField, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableNumberField, requireNullableStringField, requireNumberField, requireRecordArrayField, requireRecordField } from "./fields.ts";

export type ModelPricingMode = "rate_card" | "provider_receipt" | "unavailable";

export function modelPricingMode(value: unknown): LLMModelOption["pricing_mode"] {
  if (value === "rate_card" || value === "provider_receipt" || value === "unavailable") {
    return value;
  }
  throw new TypeError("pricing_mode must be rate_card, provider_receipt, or unavailable");
}

export function nullableModelPricingMode(value: unknown): ModelPricingMode | null {
  if (value === undefined || value === null) return null;
  return modelPricingMode(value);
}

export type UsageRange = "7d" | "30d" | "90d" | "mtd" | "all";

export interface UsageTotals extends ExtensibleRecord {
  cost_usd: number;
  cost_usd_exact: string;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  cache_write_tokens: number;
  uncached_input_tokens: number;
  cache_hit_rate: number | null;
  reasoning_tokens: number;
  total_tokens: number;
  requests: number;
  failed_requests: number;
  embedding_requests: number;
  embedding_cost_usd: number;
  embedding_cost_usd_exact: string;
}

export interface UsageBudget extends ExtensibleRecord {
  tenant_cap_usd: number;
  tenant_cap_usd_exact: string;
  recorded_monthly_cost_usd: number;
  recorded_monthly_cost_usd_exact: string;
  remaining_usd: number;
  remaining_usd_exact: string;
  percent_used: number;
}

export interface UsageByDay extends ExtensibleRecord {
  date: string;
  cost_usd: number;
  cost_usd_exact: string;
  input_tokens: number;
  output_tokens: number;
  requests: number;
}

export interface UsageByModel extends ExtensibleRecord {
  provider: string;
  model: string;
  cost_usd: number;
  cost_usd_exact: string;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  cache_write_tokens: number;
  uncached_input_tokens: number;
  cache_hit_rate: number | null;
  requests: number;
  reasoning_tokens?: number;
  is_embedding?: boolean;
}

export interface UsageByDayModel extends UsageByModel {
  date: string;
}

export interface UsageByAgent extends ExtensibleRecord {
  agent_id: string | null;
  agent_name: string | null;
  cost_usd: number;
  cost_usd_exact: string;
  requests: number;
}

export interface PrincipalDisplay {
  principal_id: string;
  kind: "human" | "service" | "system" | "unknown";
  display_name: string | null;
  source: "verified_auth" | "historical_snapshot" | null;
  observed_at: string | null;
  profile_status: "known" | "unknown" | "deleted";
}

export interface UsageByUser extends ExtensibleRecord {
  principal?: PrincipalDisplay | null;
  user_id: string | null;
  principal_type: string;
  cost_usd: number;
  cost_usd_exact: string;
  requests: number;
  budget_editable: boolean;
  user_cap_usd: number | null;
  user_cap_usd_exact: string | null;
  tenant_cap_usd: number | null;
  tenant_cap_usd_exact: string | null;
  recorded_monthly_cost_usd: number;
  recorded_monthly_cost_usd_exact: string;
  user_cap_remaining_usd: number | null;
  user_cap_remaining_usd_exact: string | null;
  user_cap_percent_used: number | null;
}

export interface UsageSummary extends ExtensibleRecord {
  range: UsageRange;
  since: string;
  totals: UsageTotals;
  budget: UsageBudget;
  by_day: UsageByDay[];
  by_day_model: UsageByDayModel[];
  by_model: UsageByModel[];
  by_agent: UsageByAgent[];
  by_user: UsageByUser[];
  comparison?: UsageComparison | null;
}

export interface UsageUserBreakdown extends ExtensibleRecord {
  range: UsageRange;
  since: string;
  user_id: string;
  totals: UsageTotals;
  by_model: UsageByModel[];
}

export interface UsageAdmissionBalance {
  settled_usd: number;
  settled_usd_exact: string;
  reserved_usd: number;
  reserved_usd_exact: string;
  authorized_usd: number;
  authorized_usd_exact: string;
  cap_usd: number | null;
  cap_usd_exact: string | null;
  remaining_usd: number | null;
  remaining_usd_exact: string | null;
}

export type UsageEnforcementPrincipalKind = "human" | "service";

export interface UsageEnforcementDiagnostic extends UsageAdmissionBalance {
  principal_id: string;
  principal_kind: UsageEnforcementPrincipalKind;
  principal?: PrincipalDisplay | null;
  limit_enabled: boolean;
  can_update: boolean;
}

export interface UsageFunderDiagnostic extends UsageAdmissionBalance {
  subject: BudgetSubject;
  generation: string;
  policy_digest: string;
  active_attempts: number;
}

export interface UsageEnforcementReconciliation {
  scope_key: string;
  tenant_name: string;
  period_start: string;
  observed_at: string;
  chat_enforcement_enabled: boolean;
  policy_id: string;
  policy_version: number;
  primary_budget: UsageFunderDiagnostic;
  user_scope: "tenant_month";
  user_budget_enabled: boolean;
  projection_revision: string;
  principals: UsageEnforcementDiagnostic[];
  next_cursor: string | null;
}

export type BudgetCounterKind =
  | "team"
  | "requested_model"
  | "resolved_model"
  | "model_family"
  | "provider"
  | "operation"
  | "service_tier"
  | "agent";

export interface BudgetCounterRule {
  counter_kind: BudgetCounterKind;
  selector: Record<string, string>;
  monthly_cap_usd: string;
  schema_version: 1;
  enabled: boolean;
  label: string | null;
}

export interface BudgetPolicyDocument {
  monthly_cap_usd: string;
  schema_version: 1;
  user_budget_enabled: boolean;
  user_monthly_cap_usd: string | null;
  counter_rules: Record<string, BudgetCounterRule>;
}

export interface BudgetPolicyTemplate {
  policy_id: string;
  version: number;
  lock_version: number;
  digest: string;
  document: BudgetPolicyDocument;
}

export interface BudgetSubject {
  provider: string;
  subject_type: string;
  subject_id: string;
  display_name: string | null;
}

export interface PrimaryBudget {
  subject: BudgetSubject;
  effective_cap_usd: number;
  effective_cap_usd_exact: string;
  recorded_monthly_cost_usd: number;
  recorded_monthly_cost_usd_exact: string;
  authorized_monthly_cost_usd: number;
  authorized_monthly_cost_usd_exact: string;
  committed_cost_usd: number;
  committed_cost_usd_exact: string;
  unsettled_reserved_usd: number;
  unsettled_reserved_usd_exact: string;
  outstanding_granted_usd: number;
  outstanding_granted_usd_exact: string;
  retained_recovery_usd: number;
  retained_recovery_usd_exact: string;
  remaining_usd: number;
  remaining_usd_exact: string;
  percent_used: number;
  over_limit: boolean;
  source: Record<string, unknown>;
}

export interface ReportingBudgetWithoutEnforcement {
  subject: BudgetSubject;
  recorded_monthly_cost_usd: number;
  recorded_monthly_cost_usd_exact: string;
  enforcement_available: false;
  authority_status: "not_enrolled" | "unavailable";
  enforcement_error: string;
}

export type BudgetUsagePrimaryBudget = PrimaryBudget | ReportingBudgetWithoutEnforcement;

export type BudgetUsageRollup = import("@es-agentflow/sdk").BudgetUsageRollupResponse;

export interface BudgetLineageRollup {
  provider: string;
  subject_type: string;
  subject_id: string;
  display_name: string | null;
  direct_cost_usd: number;
  direct_cost_usd_exact: string;
  descendant_cost_usd: number;
  descendant_cost_usd_exact: string;
  direct_requests: number;
  descendant_requests: number;
}

export interface BudgetUsageSummary {
  since: string;
  before: string;
  primary_budget: BudgetUsagePrimaryBudget;
  rollups: BudgetUsageRollup[];
  lineage: BudgetLineageRollup[];
  reporting_only: boolean;
}

export interface TenantBudget extends ExtensibleRecord {
  tenant_cap_usd: number;
  tenant_cap_usd_exact: string;
  admission_strategy: string;
  user_budget_enabled: boolean;
  policy_id: string;
  policy_version: number;
  policy_lock_version: number;
  policy_digest: string;
  primary_budget: PrimaryBudget;
  counter_rules: Record<string, BudgetCounterRule>;
  available_counter_rule_types: Record<string, unknown>[];

  monthly_budget_usd?: number | null;
  monthly_budget_usd_exact?: string | null;
  period_resets_at: string;
  reservation_usd: number | null;
  reservation_usd_exact: string | null;
}

export type UserBudget = import("@es-agentflow/sdk").UserBudgetResponse;

export type UserBudgetList = import("@es-agentflow/sdk").UserBudgetListResponse;

export function finiteNumber(raw: Record<string, unknown>, key: string): number {
  const v = raw[key];
  return typeof v === "number" && Number.isFinite(v) ? v : 0;
}

export function nullableFiniteNumber(raw: Record<string, unknown>, key: string): number | null {
  const v = raw[key];
  if (v === null || v === undefined) return null;
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function decimalStringDefault(raw: Record<string, unknown>, key: string): string {
  const value = raw[key];
  if (value === undefined) return "0";
  if (typeof value !== "string") throw new TypeError(`${key} must be a decimal string`);
  return value;
}

export function nullableDecimalString(raw: Record<string, unknown>, key: string): string | null {
  const value = raw[key];
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") throw new TypeError(`${key} must be a decimal string or null`);
  return value;
}

export function parseUsageTotals(value: unknown): UsageTotals {
  const raw = asRecord(value, "UsageTotals");
  return {
    ...raw,
    cost_usd: finiteNumber(raw, "cost_usd"),
    cost_usd_exact: decimalStringDefault(raw, "cost_usd_exact"),
    input_tokens: finiteNumber(raw, "input_tokens"),
    output_tokens: finiteNumber(raw, "output_tokens"),
    cached_tokens: finiteNumber(raw, "cached_tokens"),
    cache_write_tokens: finiteNumber(raw, "cache_write_tokens"),
    uncached_input_tokens: finiteNumber(raw, "uncached_input_tokens"),
    cache_hit_rate: nullableFiniteNumber(raw, "cache_hit_rate"),
    reasoning_tokens: finiteNumber(raw, "reasoning_tokens"),
    total_tokens: finiteNumber(raw, "total_tokens"),
    requests: finiteNumber(raw, "requests"),
    failed_requests: finiteNumber(raw, "failed_requests"),
    embedding_requests: finiteNumber(raw, "embedding_requests"),
    embedding_cost_usd: finiteNumber(raw, "embedding_cost_usd"),
    embedding_cost_usd_exact: decimalStringDefault(raw, "embedding_cost_usd_exact"),
  };
}

export function parseUsageBudget(value: unknown): UsageBudget {
  const raw: Record<string, unknown> = { recorded_monthly_cost_usd: 0, recorded_monthly_cost_usd_exact: "0", ...asRecord(value, "UsageBudget") };
  return {
    ...raw,
    tenant_cap_usd: requireNumberField(raw, "tenant_cap_usd"),
    tenant_cap_usd_exact: requireString(raw, "tenant_cap_usd_exact"),
    recorded_monthly_cost_usd: requireNumberField(raw, "recorded_monthly_cost_usd"),
    recorded_monthly_cost_usd_exact: requireString(raw, "recorded_monthly_cost_usd_exact"),
    remaining_usd: requireNumberField(raw, "remaining_usd"),
    remaining_usd_exact: requireString(raw, "remaining_usd_exact"),
    percent_used: requireNumberField(raw, "percent_used"),
  };
}

export function parseUsageByDay(value: unknown): UsageByDay {
  const raw = asRecord(value, "UsageByDay");
  return {
    ...raw,
    date: optionalString(raw["date"]) ?? "",
    cost_usd: finiteNumber(raw, "cost_usd"),
    cost_usd_exact: decimalStringDefault(raw, "cost_usd_exact"),
    input_tokens: finiteNumber(raw, "input_tokens"),
    output_tokens: finiteNumber(raw, "output_tokens"),
    requests: finiteNumber(raw, "requests"),
  };
}

export function parseUsageByModel(value: unknown): UsageByModel {
  const raw = asRecord(value, "UsageByModel");
  return {
    ...raw,
    provider: optionalString(raw["provider"]) ?? "",
    model: optionalString(raw["model"]) ?? "",
    cost_usd: finiteNumber(raw, "cost_usd"),
    cost_usd_exact: decimalStringDefault(raw, "cost_usd_exact"),
    input_tokens: finiteNumber(raw, "input_tokens"),
    output_tokens: finiteNumber(raw, "output_tokens"),
    cached_tokens: finiteNumber(raw, "cached_tokens"),
    cache_write_tokens: finiteNumber(raw, "cache_write_tokens"),
    uncached_input_tokens: finiteNumber(raw, "uncached_input_tokens"),
    cache_hit_rate: nullableFiniteNumber(raw, "cache_hit_rate"),
    requests: finiteNumber(raw, "requests"),

    ...(raw["reasoning_tokens"] !== undefined
      ? { reasoning_tokens: requireIntegerField(raw, "reasoning_tokens") }
      : {}),
    ...(raw["is_embedding"] !== undefined
      ? { is_embedding: requireBooleanField(raw, "is_embedding") }
      : {}),
  };
}

export function parseUsageByDayModel(value: unknown): UsageByDayModel {
  const raw = asRecord(value, "UsageByDayModel");
  return {
    ...parseUsageByModel(value),
    date: optionalString(raw["date"]) ?? "",
  };
}

export function parseUsageByAgent(value: unknown): UsageByAgent {
  const raw = asRecord(value, "UsageByAgent");
  return {
    ...raw,
    agent_id: optionalString(raw["agent_id"]),
    agent_name: optionalString(raw["agent_name"]),
    cost_usd: finiteNumber(raw, "cost_usd"),
    cost_usd_exact: decimalStringDefault(raw, "cost_usd_exact"),
    requests: finiteNumber(raw, "requests"),
  };
}

export function parsePrincipalDisplay(value: unknown): PrincipalDisplay {
  const raw: Record<string, unknown> = { display_name: null, source: null, observed_at: null, profile_status: "unknown", ...asRecord(value, "PrincipalDisplay") };
  assertOnlyKeys(
    raw,
    ["principal_id", "kind", "display_name", "source", "observed_at", "profile_status"],
    "PrincipalDisplay",
  );
  return {
    principal_id: requireString(raw, "principal_id"),
    kind: requireEnumField(raw, "kind", ["human", "service", "system", "unknown"] as const),
    display_name: requireNullableStringField(raw, "display_name"),
    source:
      raw["source"] === null
        ? null
        : requireEnumField(raw, "source", ["verified_auth", "historical_snapshot"] as const),
    observed_at: requireNullableStringField(raw, "observed_at"),
    profile_status: requireEnumField(raw, "profile_status", [
      "known",
      "unknown",
      "deleted",
    ] as const),
  };
}

export function usagePrincipalFields(raw: Record<string, unknown>): {
  principal?: PrincipalDisplay | null;
} {
  if (!("principal" in raw)) return {};
  if (raw["principal"] === null) return { principal: null };
  const principal = parsePrincipalDisplay(raw["principal"]);
  if (
    principal.principal_id !== (raw["principal_id"] ?? raw["user_id"]) ||
    principal.kind !== (raw["principal_kind"] ?? raw["principal_type"])
  )
    throw new TypeError("Usage principal display does not match its row identity");
  return { principal };
}

export function parseUsageByUser(value: unknown): UsageByUser {
  const raw = asRecord(value, "UsageByUser");
  return {
    ...raw,
    ...usagePrincipalFields(raw),
    user_id: optionalString(raw["user_id"]),
    principal_type: optionalString(raw["principal_type"]) ?? "",
    cost_usd: finiteNumber(raw, "cost_usd"),
    cost_usd_exact: decimalStringDefault(raw, "cost_usd_exact"),
    requests: finiteNumber(raw, "requests"),
    budget_editable: raw["budget_editable"] === true,
    user_cap_usd: nullableFiniteNumber(raw, "user_cap_usd"),
    user_cap_usd_exact: nullableDecimalString(raw, "user_cap_usd_exact"),
    tenant_cap_usd: nullableFiniteNumber(raw, "tenant_cap_usd"),
    tenant_cap_usd_exact: nullableDecimalString(raw, "tenant_cap_usd_exact"),
    recorded_monthly_cost_usd: finiteNumber(raw, "recorded_monthly_cost_usd"),
    recorded_monthly_cost_usd_exact: decimalStringDefault(raw, "recorded_monthly_cost_usd_exact"),
    user_cap_remaining_usd: nullableFiniteNumber(raw, "user_cap_remaining_usd"),
    user_cap_remaining_usd_exact: nullableDecimalString(raw, "user_cap_remaining_usd_exact"),
    user_cap_percent_used: nullableFiniteNumber(raw, "user_cap_percent_used"),
  };
}

export function parseUsageSummary(value: unknown): UsageSummary {
  const raw = asRecord(value, "UsageSummary");
  return {
    ...raw,
    range: usageRange(raw["range"]),
    since: optionalString(raw["since"]) ?? "",
    totals: parseUsageTotals(raw["totals"]),
    budget: parseUsageBudget(raw["budget"]),
    by_day: asRecordArray(raw["by_day"]).map(parseUsageByDay),
    by_day_model: asRecordArray(raw["by_day_model"]).map(parseUsageByDayModel),
    by_model: asRecordArray(raw["by_model"]).map(parseUsageByModel),
    by_agent: asRecordArray(raw["by_agent"]).map(parseUsageByAgent),
    by_user: asRecordArray(raw["by_user"]).map(parseUsageByUser),

    ...(raw["comparison"] !== undefined
      ? { comparison: raw["comparison"] === null ? null : parseUsageComparison(raw["comparison"]) }
      : {}),
  };
}

export function parseUsageUserBreakdown(value: unknown): UsageUserBreakdown {
  const raw = asRecord(value, "UsageUserBreakdown");
  return {
    ...raw,
    range: usageRange(raw["range"]),
    since: requireString(raw, "since"),
    user_id: requireString(raw, "user_id"),
    totals: parseUsageTotals(raw["totals"]),
    by_model: asRecordArray(raw["by_model"]).map(parseUsageByModel),
  };
}

export const ADMISSION_BALANCE_FIELDS = [
  "settled_usd",
  "settled_usd_exact",
  "reserved_usd",
  "reserved_usd_exact",
  "authorized_usd",
  "authorized_usd_exact",
  "cap_usd",
  "cap_usd_exact",
  "remaining_usd",
  "remaining_usd_exact",
] as const;

export function parseUsageAdmissionBalance(raw: Record<string, unknown>): UsageAdmissionBalance {
  for (const key of ["settled_usd", "reserved_usd", "authorized_usd", "cap_usd", "remaining_usd"]) {
    const value = raw[key];
    const exact = raw[`${key}_exact`];
    if ((key === "cap_usd" || key === "remaining_usd") && value === null && exact === null)
      continue;
    if (
      typeof value !== "number" ||
      !Number.isFinite(value) ||
      value < 0 ||
      typeof exact !== "string" ||
      !/^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/u.test(exact) ||
      Number(exact) !== value
    ) {
      throw new TypeError(`Invalid admission money ${key}`);
    }
  }
  return {
    settled_usd: raw["settled_usd"] as number,
    settled_usd_exact: raw["settled_usd_exact"] as string,
    reserved_usd: raw["reserved_usd"] as number,
    reserved_usd_exact: raw["reserved_usd_exact"] as string,
    authorized_usd: raw["authorized_usd"] as number,
    authorized_usd_exact: raw["authorized_usd_exact"] as string,
    cap_usd: raw["cap_usd"] as number | null,
    cap_usd_exact: raw["cap_usd_exact"] as string | null,
    remaining_usd: raw["remaining_usd"] as number | null,
    remaining_usd_exact: raw["remaining_usd_exact"] as string | null,
  };
}

export function parseUsageEnforcementDiagnostic(value: unknown): UsageEnforcementDiagnostic {
  const raw = asRecord(value, "UsageEnforcementDiagnostic");
  assertOnlyKeys(
    raw,
    [
      ...ADMISSION_BALANCE_FIELDS,
      "principal_id",
      "principal_kind",
      "principal",
      "limit_enabled",
      "can_update",
    ],
    "UsageEnforcementDiagnostic",
  );
  const principalId = requireString(raw, "principal_id");
  if (principalId.length === 0 || principalId !== principalId.trim())
    throw new TypeError("Invalid admission principal ID");
  const principalKind = requireEnumField(raw, "principal_kind", ["human", "service"] as const);
  return {
    ...parseUsageAdmissionBalance(raw),
    principal_id: principalId,
    principal_kind: principalKind,
    ...usagePrincipalFields(raw),
    limit_enabled: requireBooleanField(raw, "limit_enabled"),
    can_update: requireBooleanField(raw, "can_update"),
  };
}

export function parseUsageEnforcementReconciliation(
  value: unknown,
): UsageEnforcementReconciliation {
  const raw: Record<string, unknown> = { user_scope: "tenant_month", ...asRecord(value, "UsageEnforcementReconciliation") };
  assertOnlyKeys(
    raw,
    [
      "scope_key",
      "tenant_name",
      "period_start",
      "observed_at",
      "chat_enforcement_enabled",
      "policy_id",
      "policy_version",
      "primary_budget",
      "user_scope",
      "user_budget_enabled",
      "projection_revision",
      "principals",
      "next_cursor",
    ],
    "UsageEnforcementReconciliation",
  );
  const funder = asRecord(raw["primary_budget"], "UsageFunderDiagnostic");
  assertOnlyKeys(
    funder,
    [...ADMISSION_BALANCE_FIELDS, "subject", "generation", "policy_digest", "active_attempts"],
    "UsageFunderDiagnostic",
  );
  if (raw["user_scope"] !== "tenant_month") throw new TypeError("Invalid human admission scope");
  if (raw["next_cursor"] !== null && typeof raw["next_cursor"] !== "string")
    throw new TypeError("Invalid roster cursor");
  return {
    scope_key: requireString(raw, "scope_key"),
    tenant_name: requireString(raw, "tenant_name"),
    period_start: requireString(raw, "period_start"),
    observed_at: requireString(raw, "observed_at"),
    chat_enforcement_enabled: requireBooleanField(raw, "chat_enforcement_enabled"),
    policy_id: requireString(raw, "policy_id"),
    policy_version: requireIntegerField(raw, "policy_version"),
    primary_budget: {
      ...parseUsageAdmissionBalance(funder),
      subject: parseBudgetSubject(funder["subject"]),
      generation: requireString(funder, "generation"),
      policy_digest: requireString(funder, "policy_digest"),
      active_attempts: requireIntegerField(funder, "active_attempts"),
    },
    user_scope: "tenant_month",
    user_budget_enabled: requireBooleanField(raw, "user_budget_enabled"),
    projection_revision: requireString(raw, "projection_revision"),
    principals: requireRecordArrayField(raw, "principals").map(parseUsageEnforcementDiagnostic),
    next_cursor: raw["next_cursor"] as string | null,
  };
}

export function parseBudgetCounterRule(value: unknown): BudgetCounterRule {
  const raw = asRecord(value, "BudgetCounterRule");
  const selector = raw["selector"];
  if (!isRecord(selector) || Object.values(selector).some((item) => typeof item !== "string")) {
    throw new TypeError("selector must be a string record");
  }
  const monthlyCap = raw["monthly_cap_usd"];
  if (typeof monthlyCap !== "string" || monthlyCap.length === 0) {
    throw new TypeError("monthly_cap_usd must be a decimal string");
  }
  return {
    counter_kind: requireEnumField(raw, "counter_kind", [
      "team",
      "requested_model",
      "resolved_model",
      "model_family",
      "provider",
      "operation",
      "service_tier",
      "agent",
    ] as const),
    selector: selector as Record<string, string>,
    monthly_cap_usd: monthlyCap,
    schema_version: requireSchemaVersionOne(raw),
    enabled: requireBooleanField(raw, "enabled"),
    label: requireNullableStringField(raw, "label"),
  };
}

export function parseBudgetPolicyDocument(value: unknown): BudgetPolicyDocument {
  const raw = asRecord(value, "BudgetPolicyDocument");
  const rules = requireRecordField(raw, "counter_rules");
  const monthlyCap = requireExactStringField(raw, "monthly_cap_usd");
  const userCap = raw["user_monthly_cap_usd"];
  if (userCap !== null && typeof userCap !== "string") {
    throw new TypeError("user_monthly_cap_usd must be a decimal string or null");
  }
  return {
    monthly_cap_usd: monthlyCap,
    schema_version: requireSchemaVersionOne(raw),
    user_budget_enabled: requireBooleanField(raw, "user_budget_enabled"),
    user_monthly_cap_usd: userCap,
    counter_rules: Object.fromEntries(
      Object.entries(rules).map(([key, rule]) => [key, parseBudgetCounterRule(rule)]),
    ),
  };
}

export function parseBudgetPolicyTemplate(value: unknown): BudgetPolicyTemplate {
  const raw = asRecord(value, "BudgetPolicyTemplate");
  return {
    policy_id: requireString(raw, "policy_id"),
    version: requireIntegerField(raw, "version", 1),
    lock_version: requireIntegerField(raw, "lock_version", 1),
    digest: requireString(raw, "digest"),
    document: parseBudgetPolicyDocument(raw["document"]),
  };
}

export function parseBudgetSubject(value: unknown): BudgetSubject {
  const raw = asRecord(value, "BudgetSubject");
  return {
    provider: requireString(raw, "provider"),
    subject_type: requireString(raw, "subject_type"),
    subject_id: requireString(raw, "subject_id"),
    display_name: nullableStringField(raw, "display_name"),
  };
}

export function parsePrimaryBudget(value: unknown): PrimaryBudget {
  const raw = asRecord(value, "PrimaryBudget");
  return {
    subject: parseBudgetSubject(raw["subject"]),
    effective_cap_usd: requireNumberField(raw, "effective_cap_usd"),
    effective_cap_usd_exact: requireString(raw, "effective_cap_usd_exact"),
    recorded_monthly_cost_usd: requireNumberField(raw, "recorded_monthly_cost_usd"),
    recorded_monthly_cost_usd_exact: requireString(raw, "recorded_monthly_cost_usd_exact"),
    authorized_monthly_cost_usd: requireNumberField(raw, "authorized_monthly_cost_usd"),
    authorized_monthly_cost_usd_exact: requireString(raw, "authorized_monthly_cost_usd_exact"),
    committed_cost_usd: requireNumberField(raw, "committed_cost_usd"),
    committed_cost_usd_exact: requireString(raw, "committed_cost_usd_exact"),
    unsettled_reserved_usd: requireNumberField(raw, "unsettled_reserved_usd"),
    unsettled_reserved_usd_exact: requireString(raw, "unsettled_reserved_usd_exact"),
    outstanding_granted_usd: requireNumberField(raw, "outstanding_granted_usd"),
    outstanding_granted_usd_exact: requireString(raw, "outstanding_granted_usd_exact"),
    retained_recovery_usd: requireNumberField(raw, "retained_recovery_usd"),
    retained_recovery_usd_exact: requireString(raw, "retained_recovery_usd_exact"),
    remaining_usd: requireNumberField(raw, "remaining_usd"),
    remaining_usd_exact: requireString(raw, "remaining_usd_exact"),
    percent_used: requireNumberField(raw, "percent_used"),
    over_limit: requireBooleanField(raw, "over_limit"),
    source: requireRecordField(raw, "source"),
  };
}

export function parseReportingBudgetWithoutEnforcement(
  value: unknown,
): ReportingBudgetWithoutEnforcement {
  const raw = asRecord(value, "ReportingBudgetWithoutEnforcement");
  if (raw["enforcement_available"] !== undefined && raw["enforcement_available"] !== false) {
    throw new TypeError("enforcement_available must be false");
  }
  const authorityStatus = raw["authority_status"];
  if (authorityStatus !== "not_enrolled" && authorityStatus !== "unavailable") {
    throw new TypeError("authority_status must be not_enrolled or unavailable");
  }
  return {
    subject: parseBudgetSubject(raw["subject"]),
    recorded_monthly_cost_usd: requireNumberField(raw, "recorded_monthly_cost_usd"),
    recorded_monthly_cost_usd_exact: requireString(raw, "recorded_monthly_cost_usd_exact"),
    enforcement_available: false,
    authority_status: authorityStatus,
    enforcement_error: requireString(raw, "enforcement_error"),
  };
}

export function parseBudgetUsagePrimaryBudget(value: unknown): BudgetUsagePrimaryBudget {
  const raw = asRecord(value, "BudgetUsagePrimaryBudget");
  return "authority_status" in raw || "enforcement_available" in raw
    ? parseReportingBudgetWithoutEnforcement(raw)
    : parsePrimaryBudget(raw);
}

export function parseBudgetUsageRollup(value: unknown): BudgetUsageRollup {
  const raw = asRecord(value, "BudgetUsageRollup");
  const dimensions = requireRecordField(raw, "dimensions");
  if (Object.values(dimensions).some((item) => typeof item !== "string")) {
    throw new TypeError("dimensions must be a string record");
  }
  return {
    rollup_schema: requireString(raw, "rollup_schema"),
    dimensions: dimensions as Record<string, string>,
    cost_usd: requireNumberField(raw, "cost_usd"),
    cost_usd_exact: requireString(raw, "cost_usd_exact"),
    embedding_cost_usd: requireNumberField(raw, "embedding_cost_usd"),
    embedding_cost_usd_exact: requireString(raw, "embedding_cost_usd_exact"),
    input_tokens: requireIntegerField(raw, "input_tokens", 0),
    output_tokens: requireIntegerField(raw, "output_tokens", 0),
    cached_tokens: requireIntegerField(raw, "cached_tokens", 0),
    cache_write_tokens: requireIntegerField(raw, "cache_write_tokens", 0),
    reasoning_tokens: requireIntegerField(raw, "reasoning_tokens", 0),
    requests: requireIntegerField(raw, "requests", 0),
  };
}

export function parseBudgetLineageRollup(value: unknown): BudgetLineageRollup {
  const raw = asRecord(value, "BudgetLineageRollup");
  return {
    provider: requireString(raw, "provider"),
    subject_type: requireString(raw, "subject_type"),
    subject_id: requireString(raw, "subject_id"),
    display_name: nullableStringField(raw, "display_name"),
    direct_cost_usd: requireNumberField(raw, "direct_cost_usd"),
    direct_cost_usd_exact: requireString(raw, "direct_cost_usd_exact"),
    descendant_cost_usd: requireNumberField(raw, "descendant_cost_usd"),
    descendant_cost_usd_exact: requireString(raw, "descendant_cost_usd_exact"),
    direct_requests: requireIntegerField(raw, "direct_requests", 0),
    descendant_requests: requireIntegerField(raw, "descendant_requests", 0),
  };
}

export function parseBudgetUsageSummary(value: unknown): BudgetUsageSummary {
  const raw: Record<string, unknown> = { reporting_only: true, ...asRecord(value, "BudgetUsageSummary") };
  return {
    since: requireString(raw, "since"),
    before: requireString(raw, "before"),
    primary_budget: parseBudgetUsagePrimaryBudget(raw["primary_budget"]),
    rollups: requireRecordArrayField(raw, "rollups").map(parseBudgetUsageRollup),
    lineage: requireRecordArrayField(raw, "lineage").map(parseBudgetLineageRollup),
    reporting_only: requireBooleanField(raw, "reporting_only"),
  };
}

export function parseTenantBudget(value: unknown): TenantBudget {
  const raw: Record<string, unknown> = { admission_strategy: "maximum_billable_attempt", ...asRecord(value, "TenantBudget") };
  const tenantCap = requireNumberField(raw, "tenant_cap_usd");
  const rules = requireRecordField(raw, "counter_rules");
  const admissionStrategy = requireString(raw, "admission_strategy");
  return {
    ...raw,
    tenant_cap_usd: tenantCap,
    tenant_cap_usd_exact: requireString(raw, "tenant_cap_usd_exact"),
    admission_strategy: admissionStrategy,
    user_budget_enabled: requireBooleanField(raw, "user_budget_enabled"),
    policy_id: requireString(raw, "policy_id"),
    policy_version: requireIntegerField(raw, "policy_version", 1),
    policy_lock_version: requireIntegerField(raw, "policy_lock_version", 1),
    policy_digest: requireString(raw, "policy_digest"),
    primary_budget: parsePrimaryBudget(raw["primary_budget"]),
    counter_rules: Object.fromEntries(
      Object.entries(rules).map(([key, rule]) => [key, parseBudgetCounterRule(rule)]),
    ),
    available_counter_rule_types: requireRecordArrayField(raw, "available_counter_rule_types"),
    ...(raw["monthly_budget_usd"] === undefined
      ? {}
      : { monthly_budget_usd: nullableFiniteNumber(raw, "monthly_budget_usd") }),
    ...(raw["monthly_budget_usd_exact"] === undefined
      ? {}
      : { monthly_budget_usd_exact: nullableDecimalString(raw, "monthly_budget_usd_exact") }),
    period_resets_at: requireString(raw, "period_resets_at"),
    reservation_usd: nullableFiniteNumber(raw, "reservation_usd"),
    reservation_usd_exact: nullableDecimalString(raw, "reservation_usd_exact"),
  };
}

export function requireSchemaVersionOne(raw: Record<string, unknown>): 1 {
  if (requireIntegerField(raw, "schema_version") !== 1) {
    throw new TypeError("schema_version must be 1");
  }
  return 1;
}

export function parseUserBudget(value: unknown): UserBudget {
  const raw = asRecord(value, "UserBudget");
  const userCap = requireNumberField(raw, "user_cap_usd");
  return {
    ...raw,
    user_id: requireString(raw, "user_id"),
    user_cap_usd: userCap,
    user_cap_usd_exact: requireString(raw, "user_cap_usd_exact"),
    tenant_cap_usd: requireNumberField(raw, "tenant_cap_usd"),
    tenant_cap_usd_exact: requireString(raw, "tenant_cap_usd_exact"),
    monthly_budget_usd: requireNullableNumberField(raw, "monthly_budget_usd"),
    monthly_budget_usd_exact: requireNullableStringField(raw, "monthly_budget_usd_exact"),
    period_resets_at: requireString(raw, "period_resets_at"),
  };
}

export function parseUserBudgetList(value: unknown): UserBudgetList {
  const raw = asRecord(value, "UserBudgetList");
  return {
    ...raw,
    users: requireRecordArrayField(raw, "users").map(parseUserBudget),
  };
}

export function usageRange(value: unknown): UsageRange {
  if (value === "7d" || value === "30d" || value === "90d" || value === "mtd" || value === "all") return value;
  throw new TypeError("range must be one of: 7d, 30d, 90d, mtd, all");
}

export type UsageComparison = import("@es-agentflow/sdk").UsageComparison;

export function parseUsageComparison(value: unknown): UsageComparison {
  const raw = asRecord(value, "UsageComparison");

  return {
    cache_hit_rate_change_pp:
      raw["cache_hit_rate_change_pp"] === null
        ? null
        : requireNumberField(raw, "cache_hit_rate_change_pp"),
    cost_percent_change:
      raw["cost_percent_change"] === null ? null : requireNumberField(raw, "cost_percent_change"),
    input_tokens_percent_change:
      raw["input_tokens_percent_change"] === null
        ? null
        : requireNumberField(raw, "input_tokens_percent_change"),
    monthly_cost_percent_change:
      raw["monthly_cost_percent_change"] === null
        ? null
        : requireNumberField(raw, "monthly_cost_percent_change"),
    output_tokens_percent_change:
      raw["output_tokens_percent_change"] === null
        ? null
        : requireNumberField(raw, "output_tokens_percent_change"),
    previous_month_since: requireString(raw, "previous_month_since"),
    previous_month_until: requireString(raw, "previous_month_until"),
    previous_since: raw["previous_since"] === null ? null : requireString(raw, "previous_since"),
    previous_until: raw["previous_until"] === null ? null : requireString(raw, "previous_until"),
    requests_percent_change:
      raw["requests_percent_change"] === null
        ? null
        : requireNumberField(raw, "requests_percent_change"),
  };
}
