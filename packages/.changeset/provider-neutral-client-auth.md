---
"@es-agentflow/sdk": minor
"@es-agentflow/cli": minor
---

Authenticate against any OAuth2 or OpenID Connect provider. `UserBearer` and `M2MClientCredentials` accept `token_url` or `issuer` (discovered from `/.well-known/openid-configuration`), send RFC 6749 form-encoded token requests, and send `audience` only when set. Machine requests carry `x-agentflow-tenant` and `x-agentflow-user-id` instead of `snc-tenant` and `snc-userid`. Nothing falls back to the hosted AgentFlow Auth0 tenant any more: configure a token endpoint explicitly. `auth0_domain` still works with a deprecation warning and cannot be combined with `token_url` or `issuer`. `loadProfile` adds a `bearer` strategy for static tokens. For TypeScript users, `M2MClientCredentials.audience` and the `auth0_domain` properties are now `string | null`, and `auth0_domain` is read-only.

`agentflow login` adds `--issuer`, `--token-url` and `--device-auth-url`, plus `--method bearer` with `--token-env` for static tokens. `--auth0-domain` is deprecated, and prompts and errors no longer mention Auth0. Existing profiles saved with `auth0_domain` keep working and print a deprecation notice.
