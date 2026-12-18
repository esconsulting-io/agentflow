# Admin authentication providers

Select a registered `AdminAuthProvider` with `AGENTFLOW_ADMIN_AUTH_PROVIDER` to
switch user authentication. Unset or `default` selects the built-in provider and
keeps AgentFlow's own user authentication. Any other registered id activates
that provider without a second flag. Unknown ids, including `noop`, fail
extension startup validation.

## Registering a provider

An extension registers its providers from its `register()` callback. Every name below is exported by
`framework.extensions`, so `python -m framework.extensions.check_imports` accepts the package without an exceptions
file entry. `framework.plugins` is the host's provider registry, not a public import root.

```python
from collections.abc import Mapping
from typing import Any

from framework.extensions import (
    AuthPrincipal,
    AuthProvider,
    ScopeRef,
    TenantMapping,
    register_admin_auth_provider,
    register_tenant_mapping_provider,
)


class CustomerAuthProvider(AuthProvider):
    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None: ...


class CustomerTenantMapper:
    async def resolve_tenant_mapping(
        self, *, principal: AuthPrincipal, scope: ScopeRef | None = None
    ) -> TenantMapping | None: ...


def register() -> None:
    register_admin_auth_provider("customer", CustomerAuthProvider())
    register_tenant_mapping_provider("customer", CustomerTenantMapper())
```

`register_runtime_auth_provider`, `register_scope_directory_provider` and `register_scope_resolver`, with the
`ScopePath` and `ScopeOption` contracts, come from the same module. Each registered id is selected by its own
setting: `AGENTFLOW_ADMIN_AUTH_PROVIDER`, `AGENTFLOW_RUNTIME_AUTH_PROVIDER`, `AGENTFLOW_SCOPE_DIRECTORY_PROVIDER`,
`AGENTFLOW_SCOPE_RESOLVER_PROVIDER` and `AGENTFLOW_TENANT_MAPPING_PROVIDER` (here, `customer`).

## Provider behaviour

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
