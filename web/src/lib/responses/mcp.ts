import { asRecord, type ExtensibleRecord } from "./types.ts";
import { nullableStringField, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNullableStringField, requireRecordArrayField, requireRecordField, requireStringArrayField } from "./fields.ts";

export type McpCredentialScope = "tenant" | "user";

export type McpAuthStrategy = "none" | "static_headers";

export type McpAuthType = "none" | "static_headers" | "oauth";

export type McpCatalogStatus = "active" | "unavailable" | "needs_review";

export type McpCatalogItemStatus = "supported" | "beta" | "blocked" | "unsupported";

export type McpCatalogTransport =
  | "streamable_http"
  | "sse"
  | "stdio"
  | "local"
  | "proxy"
  | "unknown";

export type McpCatalogNextAction =
  | "oauth"
  | "static_headers"
  | "discover"
  | "blocked"
  | "unsupported";

export type McpCatalogRiskTier = "low" | "medium" | "high";

export type McpCredentialStatus = "active" | "disabled" | "needs_reauth" | "pending_projection";

export type McpOauthFlowState = "pending" | "completed" | "failed";

export interface McpCredentialSummary extends ExtensibleRecord {
  credential_scope: McpCredentialScope;
  user_id: string | null;
  auth_type: McpAuthType;
  status: McpCredentialStatus;
  background_safe: boolean;
  refreshable: boolean;
}

export interface McpServer extends ExtensibleRecord {
  id: string;
  name: string;
  display_name: string;
  description: string | null;
  icon: string | null;
  endpoint_url: string;

  available: boolean;
  auth_type: McpAuthType;
  allowed_credential_scopes: McpCredentialScope[];
  default_credential_scope: McpCredentialScope | null;
  tenant_context_header: string | null;
  oauth_issuer: string | null;
  oauth_client_id: string | null;
  oauth_scopes: string | null;

  oauth_resource: string | null;
  has_oauth_client_secret: boolean;
  catalog_digest: string | null;
  last_discovered_at: string | null;
  catalog_tool_count: number;
  imported_tool_count: number;

  credentials: McpCredentialSummary[];
}

export interface McpCredential extends McpCredentialSummary {
  id: string;
  server_id: string;
  needs_reauth: boolean;
  token_expires_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export type McpOauthFlow = import("@es-agentflow/sdk").McpOauthFlow;

export type McpOauthFlowStatus = import("@es-agentflow/sdk").McpOauthFlowStatus;

export interface McpCatalogEntry extends ExtensibleRecord {
  catalog_id: string;
  display_name: string;
  category: string;
  description: string;
  status: McpCatalogItemStatus;
  status_reason: string;
  source_urls: string[];
  transport: McpCatalogTransport;
  auth_type: McpAuthType | null;
  endpoint_url: string | null;
  server_name: string | null;
  icon: string | null;
  allowed_credential_scopes: McpCredentialScope[];
  default_credential_scope: McpCredentialScope | null;
  next_action: McpCatalogNextAction;
  installable: boolean;
  risk_tier: McpCatalogRiskTier;
  read_write_notes: string;
  supports_secretless_discovery: boolean;
  supports_secretless_oauth_metadata: boolean;
  validation_notes: string;
}

export interface McpDiscoveredTool extends ExtensibleRecord {
  remote_tool_name: string;
  title: string | null;
  description: string | null;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown> | null;
  tool_digest: string;
  imported_tool_id: string | null;
  imported_tool_name: string | null;

  imported_available: boolean;
  catalog_status: McpCatalogStatus | null;
}

export interface McpDiscovery extends ExtensibleRecord {
  server_name: string | null;
  server_version: string | null;
  protocol_version: string;
  catalog_digest: string;
  tools: McpDiscoveredTool[];
}

export const MCP_CREDENTIAL_SCOPES = ["tenant", "user"] as const;

export const MCP_AUTH_TYPES = ["none", "static_headers", "oauth"] as const;

export const MCP_CREDENTIAL_STATUSES = ["active", "disabled", "needs_reauth", "pending_projection"] as const;

export const MCP_OAUTH_FLOW_STATES = ["pending", "completed", "failed"] as const;

export const MCP_CATALOG_STATUSES = ["active", "unavailable", "needs_review"] as const;

export const MCP_CATALOG_ITEM_STATUSES = ["supported", "beta", "blocked", "unsupported"] as const;

export const MCP_CATALOG_TRANSPORTS = [
  "streamable_http",
  "sse",
  "stdio",
  "local",
  "proxy",
  "unknown",
] as const;

export const MCP_CATALOG_NEXT_ACTIONS = [
  "oauth",
  "static_headers",
  "discover",
  "blocked",
  "unsupported",
] as const;

export const MCP_CATALOG_RISK_TIERS = ["low", "medium", "high"] as const;

export function requireMcpCredentialScopes(
  record: Record<string, unknown>,
  key: string,
): McpCredentialScope[] {
  return requireStringArrayField(record, key).map((scope) => {
    if (scope !== "tenant" && scope !== "user") {
      throw new TypeError(`${key} must contain only tenant or user`);
    }
    return scope;
  });
}

export function nullableMcpEnumField<const T extends string>(
  record: Record<string, unknown>,
  key: string,
  values: readonly T[],
): T | null {
  if (!Object.hasOwn(record, key)) throw new TypeError(`${key} is required`);
  return record[key] === null ? null : requireEnumField(record, key, values);
}

function mcpCredentialPolicy(raw: Record<string, unknown>, auth: McpAuthType | null) {
  const scope = raw["default_credential_scope"] === undefined
    ? auth === "oauth" ? "user" : auth === "static_headers" ? "tenant" : null
    : nullableMcpEnumField(raw, "default_credential_scope", MCP_CREDENTIAL_SCOPES);
  return {
    default_credential_scope: scope,
    allowed_credential_scopes: raw["allowed_credential_scopes"] === undefined
      ? scope === null ? [] : [scope]
      : requireMcpCredentialScopes(raw, "allowed_credential_scopes"),
  };
}

export function parseMcpCredentialSummary(value: unknown): McpCredentialSummary {
  const raw = asRecord(value, "McpCredentialSummary");
  return {
    ...raw,
    credential_scope: requireEnumField(raw, "credential_scope", MCP_CREDENTIAL_SCOPES),
    user_id: requireNullableStringField(raw, "user_id"),
    auth_type: requireEnumField(raw, "auth_type", MCP_AUTH_TYPES),
    status: requireEnumField(raw, "status", MCP_CREDENTIAL_STATUSES),
    background_safe: requireBooleanField(raw, "background_safe"),
    refreshable: requireBooleanField(raw, "refreshable"),
  };
}

export function parseMcpCredential(value: unknown): McpCredential {
  const raw = asRecord(value, "McpCredential");
  return {
    ...parseMcpCredentialSummary(raw),
    id: requireExactStringField(raw, "id"),
    server_id: requireExactStringField(raw, "server_id"),
    needs_reauth: requireBooleanField(raw, "needs_reauth"),
    token_expires_at: requireNullableStringField(raw, "token_expires_at"),
    created_at: requireNullableStringField(raw, "created_at"),
    updated_at: requireNullableStringField(raw, "updated_at"),
  };
}

export function parseMcpOauthFlow(value: unknown): McpOauthFlow {
  const raw = asRecord(value, "McpOauthFlow");
  return {
    ...raw,
    authorization_url: requireExactStringField(raw, "authorization_url"),
    flow_id: requireExactStringField(raw, "flow_id"),
    expires_at: requireExactStringField(raw, "expires_at"),
  };
}

export function parseMcpOauthFlowStatus(value: unknown): McpOauthFlowStatus {
  const raw = asRecord(value, "McpOauthFlowStatus");
  return { ...raw, status: requireEnumField(raw, "status", MCP_OAUTH_FLOW_STATES) };
}

export function parseMcpCatalogEntry(value: unknown): McpCatalogEntry {
  const raw = asRecord(value, "McpCatalogEntry");
  const auth = nullableMcpEnumField(raw, "auth_type", MCP_AUTH_TYPES);
  return {
    ...raw,
    catalog_id: requireExactStringField(raw, "catalog_id"),
    display_name: requireExactStringField(raw, "display_name"),
    category: requireExactStringField(raw, "category"),
    description: requireExactStringField(raw, "description"),
    status: requireEnumField(raw, "status", MCP_CATALOG_ITEM_STATUSES),
    status_reason: requireExactStringField(raw, "status_reason"),
    source_urls: requireStringArrayField(raw, "source_urls"),
    transport: requireEnumField(raw, "transport", MCP_CATALOG_TRANSPORTS),
    auth_type: auth,
    endpoint_url: requireNullableStringField(raw, "endpoint_url"),
    server_name: requireNullableStringField(raw, "server_name"),
    icon: requireNullableStringField(raw, "icon"),
    ...mcpCredentialPolicy(raw, auth),
    next_action: requireEnumField(raw, "next_action", MCP_CATALOG_NEXT_ACTIONS),
    installable: requireBooleanField(raw, "installable"),
    risk_tier: requireEnumField(raw, "risk_tier", MCP_CATALOG_RISK_TIERS),
    read_write_notes: requireExactStringField(raw, "read_write_notes"),
    supports_secretless_discovery: requireBooleanField(raw, "supports_secretless_discovery"),
    supports_secretless_oauth_metadata: requireBooleanField(
      raw,
      "supports_secretless_oauth_metadata",
    ),
    validation_notes: requireExactStringField(raw, "validation_notes"),
  };
}

export function parseMcpServer(value: unknown): McpServer {
  const raw = asRecord(value, "McpServer");
  const auth = requireEnumField(raw, "auth_type", MCP_AUTH_TYPES);
  return {
    ...raw,
    id: requireExactStringField(raw, "id"),
    name: requireExactStringField(raw, "name"),
    display_name: requireExactStringField(raw, "display_name"),
    description: requireNullableStringField(raw, "description"),
    icon: requireNullableStringField(raw, "icon"),
    endpoint_url: requireExactStringField(raw, "endpoint_url"),
    available: requireBooleanField(raw, "available"),
    auth_type: auth,
    ...mcpCredentialPolicy(raw, auth),
    tenant_context_header: requireNullableStringField(raw, "tenant_context_header"),
    oauth_issuer: requireNullableStringField(raw, "oauth_issuer"),
    oauth_client_id: requireNullableStringField(raw, "oauth_client_id"),
    oauth_scopes: requireNullableStringField(raw, "oauth_scopes"),
    oauth_resource: nullableStringField(raw, "oauth_resource"),
    has_oauth_client_secret: requireBooleanField(raw, "has_oauth_client_secret"),
    catalog_digest: requireNullableStringField(raw, "catalog_digest"),
    last_discovered_at: requireNullableStringField(raw, "last_discovered_at"),
    catalog_tool_count: requireIntegerField(raw, "catalog_tool_count", 0),
    imported_tool_count: requireIntegerField(raw, "imported_tool_count", 0),
    credentials: requireRecordArrayField(raw, "credentials").map(parseMcpCredentialSummary),
  };
}

export function parseMcpDiscoveredTool(value: unknown): McpDiscoveredTool {
  const raw = asRecord(value, "McpDiscoveredTool");
  return {
    ...raw,
    remote_tool_name: requireExactStringField(raw, "remote_tool_name"),
    title: requireNullableStringField(raw, "title"),
    description: requireNullableStringField(raw, "description"),
    input_schema: requireRecordField(raw, "input_schema"),
    output_schema: raw["output_schema"] === null ? null : requireRecordField(raw, "output_schema"),
    tool_digest: requireExactStringField(raw, "tool_digest"),
    imported_tool_id: requireNullableStringField(raw, "imported_tool_id"),
    imported_tool_name: requireNullableStringField(raw, "imported_tool_name"),
    imported_available: requireBooleanField(raw, "imported_available"),
    catalog_status: nullableMcpEnumField(raw, "catalog_status", MCP_CATALOG_STATUSES),
  };
}

export function parseMcpDiscovery(value: unknown): McpDiscovery {
  const raw = asRecord(value, "McpDiscovery");
  return {
    ...raw,
    server_name: requireNullableStringField(raw, "server_name"),
    server_version: requireNullableStringField(raw, "server_version"),
    protocol_version: requireExactStringField(raw, "protocol_version"),
    catalog_digest: requireExactStringField(raw, "catalog_digest"),
    tools: requireRecordArrayField(raw, "tools").map(parseMcpDiscoveredTool),
  };
}
