# Admin and machine authentication providers

An extension can verify AgentFlow's user tokens, its machine (service) tokens, or both:

| Setting | Replaces | Registered with |
|---|---|---|
| `AGENTFLOW_ADMIN_AUTH_PROVIDER` | Built-in user verification | `register_admin_auth_provider` |
| `AGENTFLOW_MACHINE_AUTH_PROVIDER` | Built-in machine verification ([machine providers](#machine-authentication-providers)) | `register_machine_auth_provider` |

> **Warning: if users and machines share an issuer, your machine provider must define `supports`.** Without it,
> AgentFlow treats every token from a trusted user issuer as a user token, unless it has the Auth0 client-credentials
> shape. A machine token from that issuer then goes to the user verifier and can be accepted **as a user**. AgentFlow
> cannot detect this: the two tokens look the same to it.

## Admin providers

Select a registered `AdminAuthProvider` with `AGENTFLOW_ADMIN_AUTH_PROVIDER` to
switch user authentication. Unset or `default` selects the built-in provider and
keeps AgentFlow's own user authentication. Any other registered id activates
that provider without a second flag. Unknown ids, including `noop`, fail
extension startup validation.

## Registering a provider

An extension registers its providers from its `register()` callback. Every name below is exported by
`agentflow_core.extensions`, so `python -m agentflow_core.extensions.check_imports` accepts the package without an exceptions
file entry. `agentflow_core.plugins` is the host's provider registry, not a public import root.

```python
from collections.abc import Mapping
from typing import Any

from agentflow_core.extensions import (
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
setting: `AGENTFLOW_ADMIN_AUTH_PROVIDER`, `AGENTFLOW_MACHINE_AUTH_PROVIDER`, `AGENTFLOW_RUNTIME_AUTH_PROVIDER`,
`AGENTFLOW_SCOPE_DIRECTORY_PROVIDER`, `AGENTFLOW_SCOPE_RESOLVER_PROVIDER` and `AGENTFLOW_TENANT_MAPPING_PROVIDER`
(here, `customer`).

## Provider behaviour

The enabled provider owns validation of user bearer credentials and returns an
`AuthPrincipal`. There is no fallback from rejected provider user credentials to
legacy user authentication.

| Result of `authenticate` | Response |
|---|---|
| `AuthPrincipal` with `principal_type` `"user"` or `"admin"` | Signed in as that user |
| `None`, or a PyJWT `InvalidTokenError` is raised (expired, signature and audience errors included) | 401 |
| A FastAPI `HTTPException` is raised | Its own status |
| Any other exception (an unavailable provider, a key-network failure), or a result that is not a valid `AuthPrincipal` | 503 |
| `principal_type` `"machine"` or `"service"` | 403 |
| A `provider`, `issuer` or `subject` that cannot form a principal ID, or broken Unicode in one of them, in `display_name` or in `email` | 401 |
| A `provider` over 128 characters, a `display_name` over 255, or an identity whose [principal ID](authentication.md#principal-ids) is over 512 | 401 |
| A `tenant_name` that is not a valid tenant name | 403 |
| No `tenant_name`, and no tenant mapper, or one that returns `None`, another tenant or scope, or a result that is not a valid `TenantMapping` | 403 |
| No `tenant_name`, and a tenant mapper that raises | 503 when it or its dependency is unavailable, its own status for a FastAPI `HTTPException`, otherwise 403 |

AgentFlow checks the result again before using it, because `model_copy(update=...)` skips `AuthPrincipal`'s own checks.
`AuthPrincipal` refuses empty, padded and non-string values by raising a `ValueError`. Catch it and return `None`,
otherwise a bad credential gets 503, which tells the client to retry.

When AgentFlow turns a failure into a 503, it logs `auth.admin_provider.failed` with the provider ID and the type of the
exception (and of the exceptions it was raised from) or of the invalid result. It never logs the exception's text,
because it can quote the token. The same holds for a runtime auth provider (`runtime_auth.authenticate.failed`,
`runtime_auth.authenticate.rejected`, `runtime_auth.provider.config_failed`), and for a tenant mapper
(`auth.tenant_mapping.failed`, `auth.tenant_override.*`, `runtime_session.tenant_mapping*`) and a scope resolver
(`auth.scope_path.verification_failed`, `auth.runtime_scope.*`, `runtime_session.scope*`), whether they fail while a
request is authenticated or while a runtime session is launched or refreshed. Log what you need to diagnose an outage
inside the provider.

Direct machine authentication is independent: `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED`
defaults to true. Machine-shaped tokens still require the existing machine trust,
scopes, and tenant checks; user-only endpoints reject them. Disable this flag
explicitly only after migrating machine callers, or replace the built-in trust with a
[machine provider](#machine-authentication-providers). Native runtime sessions and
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
selected, and legacy machine trust while that method is enabled and no custom
machine provider is selected.
Encryption remains required. Rollback restores the previous login flow and trust
configuration before selecting `default`.

## Machine authentication providers

Use a machine provider when the built-in [trusted M2M issuers](authentication.md#machine-tokens) cannot verify your
service credentials: opaque tokens, token introspection, or your own claims. Set `AGENTFLOW_MACHINE_AUTH_PROVIDER` to
its registered id. `default` keeps the built-in verification.

```python
from collections.abc import Mapping
from typing import Any

import jwt

from agentflow_core.extensions import AuthPrincipal, AuthProvider, register_machine_auth_provider

ISSUER = "https://login.customer.example"


class ServiceAuthProvider(AuthProvider):
    """Verifies service tokens from an issuer that also signs user tokens."""

    def __init__(self, public_key: str) -> None:
        self._public_key = public_key

    def supports(self, *, token: str, unverified_claims: Mapping[str, Any] | None) -> bool:
        return unverified_claims is not None and unverified_claims.get("token_kind") == "service"

    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None:
        if token is None:
            return None
        claims = jwt.decode(
            token,
            self._public_key,
            algorithms=["RS256"],
            audience="agentflow",
            issuer=ISSUER,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
        scope = claims.get("scope", "")
        if claims.get("token_kind") != "service" or not isinstance(scope, str):
            return None
        try:
            return AuthPrincipal(
                provider="customer-services",
                issuer=ISSUER,
                subject=claims["sub"],
                principal_type="machine",
                tenant_name=claims.get("tenant"),
                scopes=tuple(scope.split()),
            )
        except ValueError:  # AuthPrincipal refuses empty, padded and non-string values.
            return None


def register() -> None:
    register_machine_auth_provider("customer", ServiceAuthProvider(public_key="..."))
```

### `supports`: which tokens are yours

`supports` is optional. It tells AgentFlow which verifier a token goes to, before anything is verified. It does not
authenticate: `authenticate` must still check everything, including the claim `supports` looked at.

- `unverified_claims` is a read-only mapping of claims nobody has verified, or `None` for a token that is not a JWT.
- It must be a plain `def` that returns `True` or `False`. Startup refuses an `async def`, something that is not a
  method, or other arguments.
- It can run on every request with a bearer token, so it must not do I/O. It is not asked about the tokens AgentFlow
  recognizes as its own (runtime-session, AgentFlow Auth broker, static-key and agent MCP access tokens) or about the
  Auth0 client-credentials shape.
- If it raises or returns anything but a bool, the request gets 503.

Define it when users and machines share an issuer (see the warning at the top), and when you also select a custom admin
provider. Startup refuses two custom providers without it, because nothing says which one owns a token.

### Which verifier gets a token

Runtime-session, AgentFlow Auth broker and static-key tokens always go to their own verifiers, and no provider sees them.
An agent MCP access token (its `iss` is `AGENT_MCP_PUBLIC_BASE_URL` and it has an `mcp_public_id` claim) belongs to the
agent MCP server, so a machine provider never sees one either: a REST route handles it as if no machine provider were
selected. With a custom machine provider, the first matching row decides for every other token. Exactly one verifier
runs, and its refusal is final.

| Token | User authentication (`AGENTFLOW_ADMIN_AUTH_PROVIDER`) | `supports` | Verifier |
|---|---|---|---|
| JWT with the Auth0 client-credentials shape (`gty`, or a `sub` ending in `@clients`) | any | not called | Machine provider |
| Any other, JWT or opaque | any | returns `True` | Machine provider |
| Any other, JWT or opaque | custom | returns `False` | Admin provider |
| Any other, JWT or opaque | `default` | returns `False` | Built-in user verifier (an opaque token gets 401) |
| Any other, JWT or opaque | any | raises, or returns a non-bool | None: 503 |
| JWT whose `iss` is a trusted user issuer | `default` | not defined | Built-in user verifier |
| Opaque, or a JWT with any other `iss` or none | `default` | not defined | Machine provider: the built-in user verifier could never accept it |
| Any | custom | not defined | Startup fails, naming both settings |

The endpoint does not change the verifier. A user-only endpoint routes the token the same way and then refuses a machine
with 403.

### What the provider returns

| Result of `authenticate` | Response |
|---|---|
| `AuthPrincipal` with `principal_type` `"machine"` or `"service"` | Signed in as that service |
| `None`, or a PyJWT `InvalidTokenError` is raised | 401 |
| A FastAPI `HTTPException` is raised | Its own status |
| Any other exception, or a result that is not a valid `AuthPrincipal` | 503 |
| `principal_type` `"user"` or `"admin"` | 403 |
| `tenant_name` missing or not a valid tenant name | 403 |
| A `provider`, `issuer` or `subject` that cannot form a principal ID, or broken Unicode in one of them or in `display_name` | 401 |
| A `provider` over 128 characters, a `display_name` (or, without one, a `subject`) over 255, or an identity whose [principal ID](authentication.md#principal-ids) is over 512 | 401 |
| `claims` that name an actor (`actor_user_id`, `actor_issuer` or `actor_provider`, plain or in AgentFlow's claim namespace) | 403 |
| `scopes` without `AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE`, when that is set | 403 |

- **Bad values in a valid token.** `AuthPrincipal` itself refuses empty, padded and non-string values by raising a
  `ValueError`. Catch it and return `None`, as the example does. Otherwise a bad credential gets 503, which tells the
  client to retry.
- **Failures.** When AgentFlow turns a failure into a 503, it logs the provider ID and the type of the exception or of
  the invalid result, never the exception's text, because it can quote the token. It logs nothing for an `HTTPException`
  you raise yourself. Log what you need to diagnose an outage inside the provider.
- **Identity.** `provider`, `issuer` and `subject` form the service's principal ID, so keep them stable. To keep the IDs
  of services you move from the built-in verifier, return the same three values: the issuer entry's `provider`
  (`auth0` for the deprecated `AUTH0_*` lists), the token's `iss` and its `sub`.
- **Tenant.** The provider must return `tenant_name`. `AGENTFLOW_AUTH_DEFAULT_TENANT`, `AGENTFLOW_AUTH_TENANT_CLAIM` and
  tenant mapping do not apply.
- **Scopes.** Permissions come only from `scopes`. A `scope` or `permissions` entry in `claims` grants nothing. If
  `AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE` (or the deprecated `AUTH0_M2M_REQUIRED_SCOPE`) is set, `scopes` must contain that
  exact value.
- **Acting for a user.** A machine provider's principal acts only as itself. The `x-agentflow-user-id` and
  `x-agentflow-tenant` headers (and their `snc-*` aliases) select nothing: when sent, they must equal `subject` and
  `tenant_name` exactly, otherwise the request gets 403. Signed delegation is available with the built-in verifier.
- **Other fields.** `display_name` names the service, and `claims` become the principal's token claims, with `iss` set to
  `issuer`. `email`, `user_id`, `tenant_id`, `metadata`, `asserted_scope` and the `*_metadata_keys` are ignored.

### Startup and the built-in settings

- A custom machine provider replaces the built-in M2M trust. Startup fails if `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` or the
  deprecated `AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES` is also set, and production no longer requires them.
- `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED` controls only the built-in verifier. Setting it to `false` does not turn a custom
  provider off.
- An id that no extension registered fails startup.
