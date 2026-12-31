import { asRecord, booleanDefault, type ExtensibleRecord, numberDefault, optionalString } from "./types.ts";
import { isObject } from "./fields.ts";

export type BrandColorRoleKind = "key" | "base" | "accent";

export type BrandCasingKind = "normal" | "uppercase" | "lowercase" | "title";

export type BrandHierarchyLevelKind = "h1" | "h2" | "h3" | "body" | "caption";

export type BrandTypographyRoleKind = "primary" | "label";

export interface BrandColorRole extends ExtensibleRecord {
  role: BrandColorRoleKind;
  name: string;
  hex: string;
  description: string | null;
}

export interface BrandColorBlendStop extends ExtensibleRecord {
  name: string;
  hex: string;
}

export interface BrandColorBlend extends ExtensibleRecord {
  name: string;
  stops: BrandColorBlendStop[];
}

export interface BrandTypographyStyle extends ExtensibleRecord {
  role: BrandTypographyRoleKind;
  family: string;
  weights: string[];
  casing: BrandCasingKind | null;
}

export interface BrandHierarchyLevel extends ExtensibleRecord {
  level: BrandHierarchyLevelKind;
  family: string;
  weight: string;
  size_px: number | null;
  casing: "normal" | "uppercase" | "lowercase" | null;
}

export type BrandLink = import("@es-agentflow/sdk").BrandLink;

export interface BrandDesignTokens extends ExtensibleRecord {
  radius_px: number[];
  spacing_px: number[];
  website_samples?: string[];
  website_images?: {label: string; url: string}[];
  shadow_tokens: string[];
}

export interface BrandProfile extends ExtensibleRecord {
  color_blends: BrandColorBlend[];
  color_usage_rules: string[];
  colors: BrandColorRole[];
  company_links: BrandLink[];
  company_name: string | null;
  design_tokens: BrandDesignTokens;
  hero_image_url: string | null;
  hierarchy: BrandHierarchyLevel[];
  overview: string | null;
  social_links: BrandLink[];
  typography: BrandTypographyStyle[];
  updated_at: string | null;
}

export interface TenantSettingsGeneral extends ExtensibleRecord {
  streaming_enabled: boolean;
  verbose_enabled: boolean;
  follow_up_enabled: boolean;
  title_regeneration_interval: number;
  show_reasoning: boolean;
}

export interface TenantSettingsPersonalization extends ExtensibleRecord {
  about_user: string;
  nickname: string;
  role: string;
  location: string;

  detected_timezone: string;
}

export interface TenantSettingsAppearance extends ExtensibleRecord {
  chat_background_css: string;
}

export interface TenantSettingsCapabilities extends ExtensibleRecord {
  memory_enabled: boolean;
}

export interface TenantSettingsModel extends ExtensibleRecord {
  selected_chat_agent_id: string | null;
}

export interface TenantSettingsAutocomplete extends ExtensibleRecord {
  enabled: boolean;
  trigger_threshold: number;
  debounce_delay: number;
}

export interface TenantSettings extends ExtensibleRecord {
  general: TenantSettingsGeneral;
  personalization: TenantSettingsPersonalization;
  appearance: TenantSettingsAppearance;
  capabilities: TenantSettingsCapabilities;
  model: TenantSettingsModel;
  autocomplete: TenantSettingsAutocomplete;
}

export interface TenantSettingsResponse extends ExtensibleRecord {
  settings: TenantSettings;

  user_id: string | null;

  tenant_name: string | null;
}

export function omitTenantSettingsKeys(
  record: Record<string, unknown>,
  keys: readonly string[],
): Record<string, unknown> {
  const sanitized = { ...record };
  for (const key of keys) {
    delete sanitized[key];
  }
  return sanitized;
}

export function parseTenantSettings(value: unknown): TenantSettings {
  const raw = isObject(value) ? asRecord(value, "TenantSettings") : {};
  const general = isObject(raw["general"]) ? asRecord(raw["general"], "general") : {};
  const personalization = isObject(raw["personalization"])
    ? asRecord(raw["personalization"], "personalization")
    : {};
  const appearance = isObject(raw["appearance"]) ? asRecord(raw["appearance"], "appearance") : {};
  const capabilities = isObject(raw["capabilities"])
    ? asRecord(raw["capabilities"], "capabilities")
    : {};
  const model = isObject(raw["model"]) ? asRecord(raw["model"], "model") : {};
  const autocomplete = isObject(raw["autocomplete"])
    ? asRecord(raw["autocomplete"], "autocomplete")
    : {};
  return {
    ...omitTenantSettingsKeys(raw, ["tools", "generation"]),
    general: {
      streaming_enabled: booleanDefault(
        general["streamingEnabled"] ?? general["streaming_enabled"],
        true,
      ),
      verbose_enabled: booleanDefault(
        general["verboseEnabled"] ?? general["verbose_enabled"],
        true,
      ),
      follow_up_enabled: booleanDefault(
        general["followUpEnabled"] ?? general["follow_up_enabled"],
        true,
      ),
      title_regeneration_interval: numberDefault(
        general["titleRegenerationInterval"] ?? general["title_regeneration_interval"],
        10,
      ),
      show_reasoning: booleanDefault(general["showReasoning"] ?? general["show_reasoning"], true),
    },
    personalization: {
      about_user:
        optionalString(personalization["aboutUser"] ?? personalization["about_user"]) ?? "",
      nickname: optionalString(personalization["nickname"]) ?? "",
      role: optionalString(personalization["role"]) ?? "",
      location: optionalString(personalization["location"]) ?? "",
      detected_timezone: optionalString(personalization["detectedTimezone"]) ?? "",
    },
    appearance: {
      chat_background_css:
        optionalString(appearance["chatBackgroundCss"] ?? appearance["chat_background_css"]) ?? "",
    },
    capabilities: {
      memory_enabled: booleanDefault(
        capabilities["memoryEnabled"] ?? capabilities["memory_enabled"],
        true,
      ),
    },
    model: {
      selected_chat_agent_id: optionalString(
        model["selectedChatAgentId"] ?? model["selected_chat_agent_id"],
      ),
    },
    autocomplete: {
      enabled: booleanDefault(autocomplete["enabled"], false),
      trigger_threshold: numberDefault(
        autocomplete["triggerThreshold"] ?? autocomplete["trigger_threshold"],
        30,
      ),
      debounce_delay: numberDefault(
        autocomplete["debounceDelay"] ?? autocomplete["debounce_delay"],
        1000,
      ),
    },
  };
}

export function parseTenantSettingsResponse(value: unknown): TenantSettingsResponse {
  const raw = isObject(value) ? asRecord(value, "TenantSettingsResponse") : {};
  const settingsRaw = raw["settings"] ?? raw;
  return {
    ...omitTenantSettingsKeys(raw, ["auth0_user_id", "auth0UserId", "tenant_id", "tenantId"]),
    settings: parseTenantSettings(settingsRaw),
    user_id: optionalString(raw["user_id"]),
    tenant_name: optionalString(raw["tenant_name"]),
  };
}
