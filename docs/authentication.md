# Authentication

AgentFlow verifies a bearer token on every authenticated request. Each token goes to exactly one verifier:

| Credential | Verifier | Configured by |
|---|---|---|
| User and machine tokens from your identity provider | Built-in OIDC/JWKS verifier | `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS`, `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` ([trusted issuers](#trusted-issuers)) |
| User tokens your own backend signs with a fixed key | Built-in static-key verifier | `AGENTFLOW_AUTH_STATIC_*` ([static signing keys](#static-signing-keys)) |
| User tokens checked by an extension | Admin authentication provider | `AGENTFLOW_ADMIN_AUTH_PROVIDER` ([admin authentication providers](admin-auth-providers.md)) |
| Runtime session tokens issued by AgentFlow | Runtime session verifier | `AGENTFLOW_RUNTIME_SESSION_*` |
| Agent MCP access tokens issued by AgentFlow | Agent MCP server | `AGENT_MCP_*` ([MCP OAuth for clients](mcp-oauth.md)) |
| AgentFlow Auth broker tokens (deprecated) | Broker verifier | `AUTH_SERVICE_*` |

The OIDC/JWKS verifier works with any OpenID Connect or JWKS-publishing identity provider: Auth0, Keycloak, Clerk,
Okta, Microsoft Entra ID and others. It checks the signature against the issuer's public keys, the `iss`, `aud` and
`exp` claims, and the credential class (user or machine). The token's `iss` picks the verifier. There is no fallback
between verifiers: a token refused by one is not retried by another.

Every variable below is listed in the [configuration reference](configuration-reference.md).

## Trusted issuers

`AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` lists the issuers whose user tokens AgentFlow accepts, and
`AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` the issuers whose machine (service) tokens it accepts. Each is a JSON array of
issuer entries:

```bash
AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS='[{"issuer": "https://idp.example.com/realms/acme", "audiences": ["agentflow-api"], "provider": "keycloak", "discovery": true}]'
```

| Field | Required | Meaning |
|---|---|---|
| `issuer` | yes | The token's `iss`, compared after removing surrounding whitespace and a trailing `/`. Must use `https`; `http` is accepted only for a loopback host with `LOCAL_DEVELOPMENT=true`. |
| `audiences` | yes | Accepted `aud` values: at least one, no duplicates. |
| `provider` | yes | The identity-system label stored in every principal ID from this issuer: lowercase letters, digits, `.`, `_` and `-`, at most 63 characters. AgentFlow's own labels (`agentflow`, `agentflow-auth`, `agentflow-dev`, `agentflow-eval`, `agentflow-operator`, `slack`, `slack-bot`, `teams`, `teams-bot`) are reserved. |
| `jwks_url` | no | Where to fetch the issuer's public keys. Use it when the key set is not at `{issuer}/.well-known/jwks.json`, or when AgentFlow reaches the provider at another address (a Docker-internal host name). Must use `https` in production-like environments unless the host is private: a non-public IP address or a single-label host name such as `keycloak`. |
| `discovery` | no | `true` reads `{issuer}/.well-known/openid-configuration` and uses its `jwks_uri`. Cannot be combined with `jwks_url`. |
| `algorithms` | no | Accepted signing algorithms; default `["RS256"]`. Only asymmetric algorithms (`RS*`, `PS*`, `ES*`, `EdDSA`) are allowed; `HS*` and `none` are rejected. |
| `tenant_claim` | no | Where this issuer's tokens carry the tenant (see [Tenants](#tenants)); overrides `AGENTFLOW_AUTH_TENANT_CLAIM`. |
| `machine_when` | M2M list only | Which of the issuer's tokens are machine credentials (see [Machine tokens](#machine-tokens)). |

Without `jwks_url` or `discovery`, keys are read from `{issuer}/.well-known/jwks.json`. Key sets are cached per URL;
a token signed with an unknown key ID refreshes the set, at most once per cooldown.

Parsing is strict. Invalid JSON, unknown fields, `null` values, wrong types, empty strings, duplicate keys or a repeated
issuer fail startup with an error that names the variable.

### Discovery

With `"discovery": true`, AgentFlow fetches the discovery document the first time it verifies a token from that
issuer, then:

- requires the document's `issuer` to equal the configured `issuer` exactly, including any trailing `/`;
- requires `jwks_uri` to use `https` and resolve to a public address, unless `LOCAL_DEVELOPMENT=true`;
- caches the document for an hour.

If the first fetch fails, requests that need that issuer get `503`, and AgentFlow retries after 30 seconds. If a later
refresh cannot be fetched, AgentFlow keeps using the last document it checked for that issuer, logs
`auth.oidc_discovery.refresh_failed`, and retries after 30 seconds. A refreshed document that fails a check is never
used and replaces the last one: requests get `503` until the issuer serves a document that passes. AgentFlow never falls
back to `{issuer}/.well-known/jwks.json` or another verifier.

### Principal IDs

AgentFlow identifies a user or service by a principal ID built from the entry's `provider`, the normalized issuer and
the token's `sub`. Conversations, budgets, grants and audit records are keyed by it. Changing an issuer's `provider` or
`issuer` changes the principal ID of everyone it signed in, and they lose access to what they own. Choose the label
once. When you move an Auth0 issuer from the deprecated `AUTH0_*` lists, set `"provider": "auth0"` to keep every
existing ID.

## Machine tokens

Machine tokens are accepted while `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED` is `true` (the default), from the issuers in
`AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS`. An entry's `machine_when` decides which tokens from its issuer are machine
credentials:

| `machine_when` | Machine credentials |
|---|---|
| `"all"` | Every token from the issuer. The default for an issuer that is not also a trusted user issuer. |
| `"auth0_client_credentials"` | Tokens with `gty` `client-credentials` or a `sub` ending in `@clients` (Auth0 client-credentials grants). |
| `{"claim": "azp", "in": ["reporting-service"]}` | Tokens whose string claim is one of the listed values. |

An issuer in both lists must set `machine_when`, and `"all"` is not allowed there because it would treat the issuer's
user tokens as machine tokens. Tokens with the Auth0 client-credentials shape are always machine credentials: a user
endpoint refuses them whichever issuer signed them.

| Variable | Default | Meaning |
|---|---|---|
| `AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE` | unset | A scope every accepted machine token must carry. |
| `AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE` | `agentflow:delegate` | The extra scope a machine token needs when it carries signed `actor_user_id`, `actor_issuer` and `actor_provider` claims to act for a user. |

## Static signing keys

If your backend already signs JWTs, AgentFlow can verify them with a key you configure: no identity provider, JWKS
endpoint or Python extension is needed. Static-key tokens are always user tokens.

> **Choose the key for production.** With an `HS*` algorithm, AgentFlow and your backend share one secret, and anyone who
> holds it can mint a valid token for any user, any tenant and any permission, including admin. Prefer
> [OIDC/JWKS](#trusted-issuers) or a static **public** key in production: AgentFlow then holds nothing that can sign a
> token. Use a shared secret for local development, or where it is stored in a secret manager and rotated.

### Quick start: use your own JWTs

1. Generate a secret with `openssl rand -hex 32`, and configure AgentFlow with it:

   ```bash
   AGENTFLOW_AUTH_STATIC_ISSUER=https://backend.example.com
   AGENTFLOW_AUTH_STATIC_AUDIENCES='["agentflow"]'
   AGENTFLOW_AUTH_STATIC_ALGORITHM=HS256
   AGENTFLOW_AUTH_STATIC_SECRET=<the generated secret>
   AGENTFLOW_AUTH_DEFAULT_TENANT=agentflow
   AGENTFLOW_LEGACY_M2M_AUTH_ENABLED=false
   ```

2. Sign a token in your backend with the same secret. In Python, with `pyjwt`:

   ```python
   import os, time, jwt

   claims = {"iss": "https://backend.example.com", "aud": "agentflow", "sub": "user-42", "exp": int(time.time()) + 900}
   print(jwt.encode(claims, os.environ["AGENTFLOW_AUTH_STATIC_SECRET"], algorithm="HS256"))
   ```

   Or in Node.js, with `jose`:

   ```js
   import { SignJWT } from "jose";

   const secret = new TextEncoder().encode(process.env.AGENTFLOW_AUTH_STATIC_SECRET);
   const token = new SignJWT().setProtectedHeader({ alg: "HS256" }).setIssuer("https://backend.example.com");
   console.log(await token.setAudience("agentflow").setSubject("user-42").setExpirationTime("15m").sign(secret));
   ```

3. Call AgentFlow with it:

   ```bash
   curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/agents
   ```

`sub` is the user's stable ID in your system. Grant permissions with a `scope` claim (space-separated, such as
`"agentflow:admin"`) or a `permissions` array. To serve several tenants, set `AGENTFLOW_AUTH_TENANT_CLAIM='["tenant"]'`
instead of the default tenant and put the tenant name in each token's `tenant` claim (see [Tenants](#tenants)).

### Settings

| Variable | Required | Meaning |
|---|---|---|
| `AGENTFLOW_AUTH_STATIC_ISSUER` | yes | The token's `iss`, compared without a trailing `/`. It only names your backend: AgentFlow never contacts it, unless you also set it as `AGENT_MCP_AUTH0_ISSUER`. No other verifier may use it. |
| `AGENTFLOW_AUTH_STATIC_AUDIENCES` | yes | JSON array of accepted `aud` values. |
| `AGENTFLOW_AUTH_STATIC_ALGORITHM` | yes | The one accepted algorithm: `HS256`, `HS384` or `HS512` with a secret; `RS*`, `PS*`, `ES*` or `EdDSA` with a public key. |
| `AGENTFLOW_AUTH_STATIC_SECRET` | one of the two | The shared secret, at least 32 bytes. Its UTF-8 bytes are the HMAC key; it is not base64-decoded. For `HS384` and `HS512`, use at least 48 and 64 bytes. |
| `AGENTFLOW_AUTH_STATIC_PUBLIC_KEY` | one of the two | The public key: PEM, or one JWK as JSON. RSA keys need at least 2048 bits. |
| `AGENTFLOW_AUTH_STATIC_PROVIDER` | no | The provider label in [principal IDs](#principal-ids); `jwt` when unset. `auth0` and AgentFlow's own labels are refused. |
| `AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET`, `AGENTFLOW_AUTH_STATIC_PREVIOUS_PUBLIC_KEY` | no | The previous key, of the same kind and for the same algorithm, accepted during a [rotation](#rotate-the-key). |

Every token must carry `iss`, `aud`, `sub` and `exp`. Runtime-session tokens (`token_use` `runtime_session`) and tokens
with the Auth0 client-credentials shape (see [Machine tokens](#machine-tokens)) are refused. To connect a Teams account,
the token must also carry `email` and `"email_verified": true`.

### Use a public key

Keep the private key in your backend and give AgentFlow only the public one:

```bash
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out signing-key.pem   # stays in your backend
openssl pkey -in signing-key.pem -pubout                                              # AGENTFLOW_AUTH_STATIC_PUBLIC_KEY
```

Set `AGENTFLOW_AUTH_STATIC_ALGORITHM=ES256` and sign with the private key and `algorithm="ES256"`. A PEM value needs its
real line breaks, so quote it in `.env`. Where a variable cannot hold line breaks, use the JWK form, which fits on one
line.

### Rotate the key

A token is checked against the current key, then the previous one. To rotate without signing anyone out:

1. Set the `_PREVIOUS_` variable to the current key and the main variable to the new key, then restart every API process.
2. Start signing with the new key in your backend.
3. Once every token signed with the old key has expired, remove the `_PREVIOUS_` variable and restart.

If a key leaks, replace it without a `_PREVIOUS_` value: every token it signed stops working at the restart.

## Tenants

Every user and machine principal belongs to a tenant.

`AGENTFLOW_AUTH_TENANT_CLAIM` is a JSON array of claim keys locating the tenant in the token, such as `["tenant"]`,
`["agentflow", "tenant"]` or `["https://example.com/tenant"]`. Keys are used literally and are never split on dots,
because namespaced claim names contain dots. An entry's `tenant_claim` overrides it for that issuer. The value at the
path must be a tenant name; any other value is refused with `403`.

When neither is set, AgentFlow reads the tenant from `{claim namespace}tenant` or the `tenant` field of the claim
object (see [Custom claims](#custom-claims)); machine tokens may also carry a top-level `tenant`.

`AGENTFLOW_AUTH_DEFAULT_TENANT` serves single-tenant installations whose provider cannot add a tenant claim. A user or
machine token without a tenant gets this tenant. Every tenant value the token does carry, at the tenant claim path or
in any of the places above, must name this tenant: another tenant, or an empty or malformed value, is refused with
`403` (`tenant_mapping_invalid`).
The value must be a canonical tenant name (lowercase, starting with a letter or digit), or the API does not start. It
does not apply to admin-provider, runtime-session or broker principals. A configured tenant-override mapping receives
it as the base tenant.

## Custom claims

AgentFlow reads its own claims (tenant, permissions, delegated actor and account context) from namespaced keys such as
`https://useagentflow.co/tenant`, or from fields of a claim object such as `{"agentflow": {"tenant": "acme"}}`.

| Variable | Default | Meaning |
|---|---|---|
| `AGENTFLOW_AUTH_CLAIM_NAMESPACE` | `https://useagentflow.co/` | Namespace prefix of AgentFlow's claims: an `http(s)` URL, normalized to end in `/`. |
| `AGENTFLOW_AUTH_CLAIM_KEY` | `agentflow` | Key of the claim object. |
| `AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY` | unset | A second claim-object key, read only for claims the primary object lacks. |
| `AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES` | unset | Extra namespaces (comma-separated, each ending in `/`), read only for claims the primary namespace lacks. |

Permissions must come from server-side role policy in your identity provider, never from user-editable profile data.

## Startup checks

The API refuses to start when:

- an issuer entry, `AGENTFLOW_AUTH_TENANT_CLAIM` or `AGENTFLOW_AUTH_DEFAULT_TENANT` is invalid;
- a deprecated variable and its replacement are both set (see [Migrating from `AUTH0_*`](#migrating-from-auth0_));
- an issuer in an `AGENTFLOW_AUTH_*` list also belongs to another verifier: `AUTH_SERVICE_ISSUER`,
  `AGENTFLOW_RUNTIME_SESSION_ISSUER` (or the built-in `agentflow-runtime`), or `AGENT_MCP_PUBLIC_BASE_URL`. The same
  issuer may appear in both the user and M2M lists, with `machine_when`;
- `AGENTFLOW_AUTH_STATIC_*` is incomplete, sets both a secret and a public key, or holds a key that does not fit its
  algorithm: a secret under 32 bytes, a public key or certificate as the secret, a private key as the public key, or
  another key type;
- a static secret equals `AGENTFLOW_RUNTIME_SESSION_SECRET` or `AGENT_MCP_TOKEN_SECRET`;
- `AGENTFLOW_AUTH_STATIC_ISSUER` also belongs to any other verifier, including the deprecated `AUTH0_*` lists;
- `AGENTFLOW_AUTH_STATIC_*` is set together with an admin authentication provider (`AGENTFLOW_ADMIN_AUTH_PROVIDER`);
- `AGENT_MCP_SERVER_ENABLED` is `true`, user tokens are trusted through `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` or
  `AGENTFLOW_AUTH_STATIC_*`, and `AGENT_MCP_AUTH0_ISSUER` is none of those issuers. This is not checked while the
  deprecated `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES` is set;
- a production-like environment has no trusted user issuers (unless it has a static-key issuer or an admin
  authentication provider), or no trusted M2M issuers while `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED` is `true`.

## Examples

### Auth0

One Auth0 tenant signs both user tokens and client-credentials machine tokens. Auth0 publishes keys at
`{issuer}/.well-known/jwks.json`, so no key source is needed. Its issuer ends in `/`.

```bash
AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS='[{"issuer": "https://your-tenant.us.auth0.com/", "audiences": ["https://api.example.com"], "provider": "auth0"}]'
AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS='[{"issuer": "https://your-tenant.us.auth0.com/", "audiences": ["https://api.example.com"], "provider": "auth0", "machine_when": "auth0_client_credentials"}]'
AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE=agentflow:m2m
```

Add the tenant and permissions to access tokens in a post-login Action, under the claim namespace:
`api.accessToken.setCustomClaim("https://useagentflow.co/tenant", tenantName)`.

### Keycloak

Keycloak publishes keys at `{issuer}/protocol/openid-connect/certs`, so use discovery, or `jwks_url` when AgentFlow
reaches Keycloak at an internal address. Add an audience mapper so access tokens carry `agentflow-api`, and a mapper
that writes the tenant to a `tenant` claim. Service-account tokens are told apart by their `azp` (the client ID).

```bash
AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS='[{"issuer": "https://sso.example.com/realms/acme", "audiences": ["agentflow-api"], "provider": "keycloak", "jwks_url": "http://keycloak:8080/realms/acme/protocol/openid-connect/certs"}]'
AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS='[{"issuer": "https://sso.example.com/realms/acme", "audiences": ["agentflow-api"], "provider": "keycloak", "jwks_url": "http://keycloak:8080/realms/acme/protocol/openid-connect/certs", "machine_when": {"claim": "azp", "in": ["reporting-service"]}}]'
AGENTFLOW_AUTH_TENANT_CLAIM='["tenant"]'
```

### Clerk

Clerk's issuer is your Frontend API URL and its keys are at `{issuer}/.well-known/jwks.json`. Clerk session tokens
carry no `aud` by default: create a JWT template that sets `aud` and a claim with the AgentFlow tenant name, and have
your client send that template's token. A single-tenant installation can use a default tenant instead of a claim.

```bash
AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS='[{"issuer": "https://clerk.example.com", "audiences": ["agentflow-api"], "provider": "clerk"}]'
AGENTFLOW_AUTH_DEFAULT_TENANT=acme
AGENTFLOW_LEGACY_M2M_AUTH_ENABLED=false
```

## Migrating from `AUTH0_*`

The `AUTH0_*` names keep working until they are removed in a later release. While any are set, the API logs one
`auth.config.deprecated` warning at startup listing them. Setting a deprecated variable together with its replacement
fails startup naming both. Set means present in the environment: remove the deprecated variable rather than leaving
it empty, since an empty variable still counts.

| Deprecated | Replacement |
|---|---|
| `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES` (`issuer\|audience[;audience]`) | `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS`, one entry per issuer with `"provider": "auth0"` |
| `AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES` | `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS`, with `"provider": "auth0"` and `"machine_when": "auth0_client_credentials"` |
| `AUTH0_ALGORITHMS` | Each entry's `algorithms`. It applies only to the deprecated lists, so it may stay while one of them is still set; setting it with only the new lists fails startup. |
| `AUTH0_M2M_REQUIRED_SCOPE` | `AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE` |
| `AUTH0_M2M_DELEGATION_REQUIRED_SCOPE` | `AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE` |
| `AUTH0_CLAIM_NAMESPACE` | `AGENTFLOW_AUTH_CLAIM_NAMESPACE` (must be an `http(s)` URL) |
| `AUTH0_CLAIM_KEY` | `AGENTFLOW_AUTH_CLAIM_KEY` |
| `AUTH0_LEGACY_CLAIM_KEY` | `AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY` |
| `AUTH0_LEGACY_CLAIM_NAMESPACES` | `AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES` |
| `AUTH0_DOMAIN`, `AUTH0_ISSUER` | None. They only supply a fallback issuer for principals built without an `iss` claim under the deprecated lists. |
| `AUTH_SERVICE_ISSUER`, `AUTH_SERVICE_AUDIENCE`, `AUTH_SERVICE_JWKS_URL`, `AUTH_SERVICE_ALGORITHMS` | None. The AgentFlow Auth broker verifier is deprecated. |

Tokens verified through the deprecated lists keep provider `auth0` and the same principal IDs. To move without
changing any principal ID, give each Auth0 issuer `"provider": "auth0"` and keep its `issuer` value, then delete the
deprecated variables in the same change.

A deprecated trust list that names an issuer another verifier owns (for example `AUTH_SERVICE_ISSUER`) logs an
`auth.config.issuer_overlap` warning; the `AGENTFLOW_AUTH_*` lists refuse it. Remove the issuer from one of them before
migrating.

Code that imports `app.middleware.auth0_middleware` still works and gets a `DeprecationWarning`. Extensions import
`get_current_principal`, `get_current_user`, `security` and `AuthenticatedPrincipal` from `app.extension_api`.

## Coming next

- **Agent MCP sign-in with any OIDC provider** (ES-1135): the agent MCP server signs users in through a generic OIDC
  client instead of the `AGENT_MCP_AUTH0_*` settings. Until then, `AGENT_MCP_AUTH0_ISSUER`
  must be a trusted user issuer (see [Startup checks](#startup-checks)).
