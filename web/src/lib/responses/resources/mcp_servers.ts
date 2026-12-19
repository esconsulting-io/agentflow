import { type McpAuthStrategy, type McpAuthType, type McpCredentialScope } from "../mcp.ts";

export interface McpServerOauthClientOptions {
  oauth_issuer?: string | null;
  oauth_client_id?: string | null;
  oauth_client_secret?: string | null;
  oauth_scopes?: string | null;

  oauth_resource?: string | null;
}

export interface McpServerCreateOptions extends McpServerOauthClientOptions {
  name: string;
  display_name: string;
  description?: string | null;
  icon?: string | null;
  endpoint_url: string;

  auth_type: McpAuthType;
  tenant_context_header?: string | null;
}

export interface McpServerUpdateOptions extends McpServerOauthClientOptions {
  display_name?: string | null;
  description?: string | null;
  icon?: string | null;
  endpoint_url?: string | null;
  auth_type?: McpAuthType | null;
  tenant_context_header?: string | null;

  available?: boolean | null;
}

export interface McpCredentialUpsertOptions {
  credential_scope: McpCredentialScope;

  auth_type: McpAuthStrategy;
  payload?: Record<string, unknown> | null;
  background_safe?: boolean;
  refreshable?: boolean;
}
