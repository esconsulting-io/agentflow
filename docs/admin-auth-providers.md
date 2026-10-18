# Admin authentication providers

Select a registered `AdminAuthProvider` with `AGENTFLOW_ADMIN_AUTH_PROVIDER` to
switch user authentication. Unset, `default`, and `noop` retain existing user
authentication. Custom selection activates the provider without a second flag.
Unknown providers fail extension startup validation. Deployments that previously
selected an unused custom provider must select `default` to retain their existing
login behavior when adopting this change.

The enabled provider owns validation of user bearer credentials and returns an
`AuthPrincipal`. Returning `None` or raising a PyJWT `InvalidTokenError` (including
expired/signature/audience errors) rejects with 401. HTTP exceptions retain their
status; unavailable providers and key-network failures return 503. There is no
fallback from rejected provider user credentials to legacy user authentication.

Direct machine authentication is independent: `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED`
defaults to true. Machine-shaped tokens still require the existing machine trust,
scopes, and tenant checks; user-only endpoints reject them. Disable this flag
explicitly only after migrating machine callers. Native runtime sessions and
separately configured auth-service credentials retain their existing verifiers.
The provider never grants those credentials additional permissions.

Providers must verify issuer, audience, signature, validity, and permissions.
Core uses their explicit identity and scopes. If `tenant_name` is omitted, core
resolves it through the configured `TenantMappingProvider`, passing the verified
principal and selected scope (or verified asserted scope). A returned mapping
must match the configured provider, requested scope, and any requested tenant.
No mapping, invalid/mismatched mapping, or no configured mapper fails closed;
an unavailable mapper returns 503. Token claims and request headers alone never
supply the tenant. Explicit provider tenants retain existing scoped override rules.

User dependencies, general principal dependencies, and tenant lookup share one
token verifier. The caller purpose preserves user-only trust rules and legacy
fallback behavior without duplicating provider routing. Authentication and any
initial tenant resolution are cached only for the same token within one request,
bounding mapping I/O to one initial lookup. Existing
service-tier and budget bindings remain in place.

Production startup requires legacy user trust unless a custom admin provider is
selected, and legacy machine trust while that method is enabled.
Encryption remains required. Rollback restores the previous login flow and trust
configuration before selecting `default`.
