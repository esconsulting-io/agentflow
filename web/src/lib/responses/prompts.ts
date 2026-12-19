import { asRecord, booleanDefault, type ExtensibleRecord } from "./types.ts";
import { assertOnlyKeys, nullableIntegerField, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNonEmptyString, requireNullableStringField, requireRecordArrayField, requireRecordField, requireStringArrayField } from "./fields.ts";
import { PROMPT_BLOCK_MESSAGES } from "./conversations.ts";

export type PromptBlockCatalog = Omit<import("@es-agentflow/sdk").PromptBlockCatalog, "blocks"> & { blocks: PromptBlockCatalogItem[] };

export type AgentPromptBlocks = Omit<import("@es-agentflow/sdk").AgentPromptBlocksResponse, "blocks"> & { blocks: PromptBlockCatalogItem[] };

export type PromptBlockCapabilities = import("@es-agentflow/sdk").PromptBlockCapabilities;

export type PromptBlockLane =
  | "agent_instructions"
  | "conversation_context"
  | "user_turn_context"
  | "reminders";

export type PromptBlockCatalogItem = import("@es-agentflow/sdk").PromptBlockCatalogItem & ExtensibleRecord;

export type PromptTemplateInput = import("@es-agentflow/sdk").PromptTemplateInput;

export interface AgentPromptFullPreview extends ExtensibleRecord {
  system_prompt: string;
  messages: Record<string, unknown>[];
  tokens_estimated: number;
  assigned_blocks: { block_id: string; label: string }[];
  rendered_blocks: { block_id: string; body: string }[];
  invocation_mode: "direct" | "delegated";
  unavailable_sections: {
    section: "tools" | "skills" | "artifacts" | "knowledge_bases" | "sub_agents";
    reason: string;
  }[];
}

export function requiredPromptChips(raw: Record<string, unknown>, key: string): PromptChip[] {
  if (!Array.isArray(raw[key])) {
    throw new TypeError(`${key} must be an array`);
  }
  if (raw[key].length > 8) {
    throw new TypeError(`${key} cannot contain more than 8 entries`);
  }
  return raw[key].map(parsePromptChip);
}

export function requirePromptChipSource(raw: Record<string, unknown>, key: string): PromptChipSource {
  const value = raw[key];
  if (value !== "default" && value !== "agent_override") {
    throw new TypeError(`${key} is not supported`);
  }
  return value;
}

export const PROMPT_BLOCK_TYPES = ["static", "dynamic"] as const;

export const PROMPT_BLOCK_MODES = ["cached", "real_time"] as const;

export const PROMPT_BLOCK_SCOPES = ["conversation", "turn"] as const;

export function promptBlockOwnerScope(raw: Record<string, unknown>): Record<string, string> | null {
  const value = raw["owner_scope"];
  if (value === undefined || value === null) return null;
  const scope = asRecord(value, "owner_scope");
  for (const [key, entry] of Object.entries(scope)) {
    if (typeof entry !== "string") throw new TypeError(`owner_scope.${key} must be a string`);
  }
  return scope as Record<string, string>;
}

export function parsePromptBlockCatalog(value: unknown): PromptBlockCatalog {
  const raw = asRecord(value, "PromptBlockCatalog");
  return {
    ...raw,
    blocks: requireRecordArrayField(raw, "blocks").map(parsePromptBlockCatalogItem),
    catalog_revision: requireExactStringField(raw, "catalog_revision"),
    available_inputs: requireRecordArrayField(raw, "available_inputs").map(
      parsePromptTemplateInput,
    ),
    available_categories: requireStringArrayField(raw, "available_categories"),
  };
}

export function parseAgentPromptBlocks(value: unknown): AgentPromptBlocks {
  const raw = asRecord(value, "AgentPromptBlocks");
  return {
    ...parsePromptBlockCatalog(raw),
    prompt_block_ids: requireStringArrayField(raw, "prompt_block_ids"),
    effective_prompt_block_ids: requireStringArrayField(raw, "effective_prompt_block_ids"),
    configuration_source: requireEnumField(raw, "configuration_source", [
      "system",
      "user",
    ] as const),
    revision: requireIntegerField(raw, "revision", 0),
    last_updated: requireExactStringField(raw, "last_updated"),
  };
}

export function parsePromptBlockCatalogItem(value: unknown): PromptBlockCatalogItem {
  const raw = asRecord(value, "PromptBlockCatalogItem");
  const capabilities = requireRecordField(raw, "capabilities");
  return {
    ...raw,
    id: requireExactStringField(raw, "id"),
    label: requireExactStringField(raw, "label"),
    category: requireExactStringField(raw, "category"),
    description: requireExactStringField(raw, "description"),
    block_type: requireEnumField(raw, "block_type", PROMPT_BLOCK_TYPES),
    body: requireNullableStringField(raw, "body"),
    available: requireBooleanField(raw, "available"),
    can_manage: booleanDefault(raw["can_manage"], false),
    message: requireEnumField(raw, "message", PROMPT_BLOCK_MESSAGES),
    mode: requireEnumField(raw, "mode", PROMPT_BLOCK_MODES),
    scope: requireEnumField(raw, "scope", PROMPT_BLOCK_SCOPES),
    tags: requireStringArrayField(raw, "tags"),
    order: nullableIntegerField(raw, "order"),
    ttl: nullableIntegerField(raw, "ttl"),
    source_kind: requireEnumField(raw, "source_kind", [
      "literal",
      "template",
      "managed_runtime",
    ] as const),
    ownership: requireEnumField(raw, "ownership", ["framework", "tenant", "agent"] as const),
    lane: requireEnumField(raw, "lane", [
      "agent_instructions",
      "conversation_context",
      "user_turn_context",
      "reminders",
    ] as const),
    revision: nullableIntegerField(raw, "revision", 1),
    owner_agent_id: requireNullableStringField(raw, "owner_agent_id"),
    owner_scope: promptBlockOwnerScope(raw),
    has_shared_baseline: requireBooleanField(raw, "has_shared_baseline"),
    slot_id: requireExactStringField(raw, "slot_id"),
    slot_index: requireIntegerField(raw, "slot_index", 0),
    used_inputs: requireStringArrayField(raw, "used_inputs"),
    capabilities: {
      ...capabilities,
      can_edit: requireBooleanField(capabilities, "can_edit"),
      can_remove: requireBooleanField(capabilities, "can_remove"),
      can_reorder: requireBooleanField(capabilities, "can_reorder"),
      can_duplicate: requireBooleanField(capabilities, "can_duplicate"),
      can_change_placement: requireBooleanField(capabilities, "can_change_placement"),
    },
  };
}

export function parsePromptTemplateInput(value: unknown): PromptTemplateInput {
  const raw = asRecord(value, "PromptTemplateInput");
  return {
    ...raw,
    name: requireExactStringField(raw, "name"),
    placeholder: requireExactStringField(raw, "placeholder"),
    description: requireExactStringField(raw, "description"),
    availability: requireEnumField(raw, "availability", ["always", "contextual"] as const),
    sensitive: requireBooleanField(raw, "sensitive"),
  };
}

export function parseAgentPromptFullPreview(value: unknown): AgentPromptFullPreview {
  const raw = asRecord(value, "AgentPromptFullPreview");
  return {
    ...raw,
    system_prompt: requireExactStringField(raw, "system_prompt"),
    messages: requireRecordArrayField(raw, "messages"),
    tokens_estimated: requireIntegerField(raw, "tokens_estimated", 0),
    assigned_blocks: requireRecordArrayField(raw, "assigned_blocks").map((block) => ({
      block_id: requireExactStringField(block, "block_id"),
      label: requireExactStringField(block, "label"),
    })),
    rendered_blocks: requireRecordArrayField(raw, "rendered_blocks").map((block) => ({
      block_id: requireExactStringField(block, "block_id"),
      body: requireExactStringField(block, "body"),
    })),
    invocation_mode: requireEnumField(raw, "invocation_mode", ["direct", "delegated"] as const),
    unavailable_sections: requireRecordArrayField(raw, "unavailable_sections").map((section) => ({
      section: requireEnumField(section, "section", [
        "tools",
        "skills",
        "artifacts",
        "knowledge_bases",
        "sub_agents",
      ] as const),
      reason: requireExactStringField(section, "reason"),
    })),
  };
}

export const PROMPT_CHIP_ICONS = [
  "label",
  "label-3",
  "flag",
  "star_outline",
  "person",
  "group",
  "contacts",
  "event",
  "calendar",
  "clipboard_document_check",
  "clock",
  "email",
  "bolt",
  "filter",
  "keyword-tag",
  "database",
  "dashboard",
  "insights",
  "kpi",
  "book",
  "chat",
] as const;

export type PromptChipIcon = import("@es-agentflow/sdk").PromptChip["icon"];

export interface PromptChip {
  icon: PromptChipIcon;
  label: string;
  prompt: string;
  target_agent_name?: string | null;
}

export type PromptChipSource = "default" | "agent_override";

export function parsePromptChip(value: unknown): PromptChip {
  const raw = asRecord(value, "PromptChip");
  const target = raw["target_agent_name"];
  const targetAgentName =
    target === undefined || target === null
      ? target
      : requireNonEmptyString(target, "target_agent_name");
  if (typeof targetAgentName === "string" && targetAgentName.length > 255)
    throw new TypeError("target_agent_name cannot exceed 255 characters");
  assertOnlyKeys(raw, ["icon", "label", "prompt", "target_agent_name"], "PromptChip");
  const icon = requireExactStringField(raw, "icon");
  if (!(PROMPT_CHIP_ICONS as readonly string[]).includes(icon)
    && !/^crew-(lead|think|know|act|protect|measure|under-the-hood)$/.test(icon)
    && !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(icon)) {
    throw new TypeError("icon must be a supported prompt icon or custom icon identifier");
  }
  const label = requireNonEmptyString(raw["label"], "label");
  const prompt = requireNonEmptyString(raw["prompt"], "prompt");
  if (label.length > 120) {
    throw new TypeError("label cannot exceed 120 characters");
  }
  if (prompt.length > 4_000) {
    throw new TypeError("prompt cannot exceed 4000 characters");
  }
  return {
    icon,
    label,
    prompt,

    ...(targetAgentName !== undefined ? { target_agent_name: targetAgentName } : {}),
  };
}
