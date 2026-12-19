export interface LLMCredentialOptions {
  provider: string;
  api_key?: string | null;
  auth_mode?: string | null;
  aws_region?: string | null;
  aws_access_key_id?: string | null;
  aws_secret_access_key?: string | null;
  aws_session_token?: string | null;
}

export interface LLMConfigurationSaveOptions extends LLMCredentialOptions {
  allowed_models?: readonly string[] | null;
  model_preferences?: Record<string, unknown> | null;
  pricing_authorization?: "standard_list" | null;
}

export interface LLMKeyTestOptions extends LLMCredentialOptions {
  models?: readonly string[] | null;
}

export interface LLMModelDiscoveryOptions extends LLMCredentialOptions {
  allowed_models?: readonly string[] | null;
  model_preferences?: Record<string, unknown> | null;
  pricing_authorization?: "standard_list" | null;
}

export interface LLMModelAvailabilityOptions {
  disabled_providers: string[];
  enabled_models: string[];
}
