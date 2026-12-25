# Authentication

AgentFlow verifies a bearer token on every authenticated request. Each token goes to exactly one verifier:

| Credential | Verifier | Configured by |
|---|---|---|
| User and machine tokens from your identity provider | Built-in OIDC/JWKS verifier | `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS`, `AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS` ([trusted issuers](#trusted-issuers)) |
| User tokens your own backend signs with a fixed key | Built-in static-key verifier | `AGENTFLOW_AUTH_STATIC_*` ([static signing keys](#static-signing-keys)) |
| User tokens checked by an extension | Admin authentication provider | `AGENTFLOW_ADMIN_AUTH_PROVIDER` ([admin providers](admin-auth-providers.md#admin-providers)) |
| Machine tokens checked by an extension | Machine authentication provider | `AGENTFLOW_MACHINE_AUTH_PROVIDER` ([machine providers](admin-auth-providers.md#machine-authentication-providers)) |
| Runtime session tokens issued by AgentFlow | Runtime session verifier | `AGENTFLOW_RUNTIME_SESSION_*` |
| Agent MCP access tokens issued by AgentFlow | Agent MCP server | `AGENT_MCP_*` ([Agent MCP sign-in](#agent-mcp-sign-in)) |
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

A verified token whose identity cannot form a principal ID gets 401 `principal_id_invalid`, for users and services alike.
That is an issuer of only slashes; an identity, name or email that has no UTF-8 encoding, such as the JSON string
`"\ud800"`; a principal ID over 512 characters; a provider label over 128; or a name over 255. A
machine's name is its client ID, or its `sub` when it has none. A tenant claim that is not a valid tenant name gets 403.

## Machine tokens

Machine tokens are accepted while `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED` is `true` (the default), from the issuers in
`AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS`. An entry's `machine_when` decides which tokens from its issuer are machine
credentials:

| `machine_when` | Machine credentials |
|---|---|
| `"all"` | Every token from the issuer. The default for an issuer that is not also a trusted user issuer. |
| `"auth0_client_credentials"` | Tokens whose `gty` is, or lists, `client-credentials`, or whose `sub` ends in `@clients` (Auth0 client-credentials grants). |
| `{"claim": "azp", "in": ["reporting-service"]}` | Tokens whose string claim is one of the listed values. |

An issuer in both lists must set `machine_when`, and `"all"` is not allowed there because it would treat the issuer's
user tokens as machine tokens. Tokens with the Auth0 client-credentials shape are always machine credentials: a user
endpoint refuses them whichever issuer signed them.

| Variable | Default | Meaning |
|---|---|---|
| `AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE` | unset | A scope every accepted machine token must carry. |
| `AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE` | `agentflow:delegate` | The extra scope a machine token needs when it carries signed `actor_user_id`, `actor_issuer` and `actor_provider` claims to act for a user. |

To verify machine tokens in an extension instead, select a
[machine authentication provider](admin-auth-providers.md#machine-authentication-providers). It replaces the M2M list: the
two cannot be configured together.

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
| `AGENTFLOW_AUTH_STATIC_ISSUER` | yes | The token's `iss`, compared without a trailing `/`. It only names your backend: AgentFlow never contacts it, unless you also set it as the [agent MCP sign-in](#agent-mcp-sign-in) issuer. No other verifier may use it. |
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

## Agent MCP sign-in

With `AGENT_MCP_SERVER_ENABLED=true`, MCP clients such as Claude connect to opted-in agents. AgentFlow is the OAuth
server those clients use, and it signs each user in at your identity provider first.

Create a confidential web client at the provider, allow it the authorization code and refresh token grants, and
register this callback URL:

```text
{AGENT_MCP_PUBLIC_BASE_URL}/oauth/callback/oidc
```

```bash
AGENT_MCP_SERVER_ENABLED=true
AGENT_MCP_PUBLIC_BASE_URL=https://api.example.com
AGENT_MCP_TOKEN_SECRET=...   # at least 32 bytes
ENCRYPTION_KEY=...           # encrypts the stored refresh tokens
AGENT_MCP_OIDC_ISSUER=https://sso.example.com/realms/acme
AGENT_MCP_OIDC_CLIENT_ID=agentflow-mcp
AGENT_MCP_OIDC_CLIENT_SECRET=...
```

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_MCP_OIDC_ISSUER` | required | The provider's issuer, exactly as its discovery document states it, including whether it ends in `/`. Must use `https`; `http` is accepted only for a loopback host with `LOCAL_DEVELOPMENT=true`. |
| `AGENT_MCP_OIDC_CLIENT_ID`, `AGENT_MCP_OIDC_CLIENT_SECRET` | required | The web client. AgentFlow sends both in the token request body (`client_secret_post`). |
| `AGENT_MCP_OIDC_AUDIENCE` | unset | The `audience` parameter of the login request, for providers that use one (Auth0). Not sent when unset. |
| `AGENT_MCP_OIDC_SCOPES` | `openid profile email offline_access` | The scopes requested at login. Must include `openid`. |
| `AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT`, `AGENT_MCP_OIDC_TOKEN_ENDPOINT` | unset | Use these instead of discovery. Set both or neither. |

The provider must:

- **Issue JWT access tokens the user verifier accepts.** AgentFlow identifies the user from the access token, never
  from the ID token alone. The token must therefore pass the same checks as an API request: its issuer is in
  `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` or is `AGENTFLOW_AUTH_STATIC_ISSUER`, its `aud` is one of that issuer's
  audiences, and it carries the tenant unless a default tenant is set. Its issuer must also be
  `AGENT_MCP_OIDC_ISSUER`: a token from another trusted issuer is refused. If the provider returns an opaque token, or
  a token for another API, request one for AgentFlow with `AGENT_MCP_OIDC_AUDIENCE` (Auth0) or a scope of your API
  (Entra ID: `api://{app-id}/{scope}`, with the API's `requestedAccessTokenVersion` set to `2` so its tokens carry the
  v2.0 issuer).
- **Return a refresh token.** AgentFlow stores it encrypted with `ENCRYPTION_KEY` and never shows it to the MCP
  client. It uses the token to check the user's current permissions each time it issues or renews an MCP token, and to
  run agents as that user. Without one, the connection cannot be completed. Most providers need the `offline_access`
  scope.
- **Accept the client secret in the request body.** Allow `client_secret_post` for the client. Many providers default
  to `client_secret_basic`, and then refuse the code exchange with `invalid_client`.

Sign-in works only with the built-in user verifier (`AGENTFLOW_ADMIN_AUTH_PROVIDER=default`).

When the provider rotates refresh tokens, AgentFlow stores the replacement. When the provider refuses a stored token
because the user's session ended (such as `invalid_grant`), AgentFlow deletes it and the MCP client asks the user to
sign in again. Any other refusal, such as `invalid_client` or `unauthorized_client` for a wrong client secret, keeps
the stored token: the MCP client gets `temporarily_unavailable` until the configuration is fixed.

### Endpoints

By default AgentFlow reads the authorization and token endpoints from the issuer's discovery document, under the rules
in [Discovery](#discovery). Both endpoints must use `https` and resolve to a public address, unless
`LOCAL_DEVELOPMENT=true`. AgentFlow checks them before each use, because the token endpoint receives the client secret
and refresh tokens, and it does not follow redirects from them. If discovery fails or an endpoint is refused, the MCP
client gets a `temporarily_unavailable` error, AgentFlow logs `agent_mcp.oauth.discovery_failed` with the reason, and
stored sign-ins are kept. An `AGENT_MCP_OIDC_ISSUER` that differs from the document's `issuer` only by a trailing `/`
passes the startup checks and fails here.

Set the two endpoint variables when the provider has no discovery document, or when AgentFlow reaches it at an internal
address. They must use `https` unless the host is private (a non-public IP address or a single-label host name such as
`keycloak`) or `LOCAL_DEVELOPMENT=true`. The authorization endpoint is opened in the user's browser, so it must be
reachable from there:

```bash
AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT=https://sso.example.com/realms/acme/protocol/openid-connect/auth
AGENT_MCP_OIDC_TOKEN_ENDPOINT=http://keycloak:8080/realms/acme/protocol/openid-connect/token
```

When a user disconnects an MCP client, AgentFlow revokes the stored refresh token at the discovery document's
`revocation_endpoint`. With configured endpoints, or when the document has no `revocation_endpoint`, it only deletes
its own copy: the refresh token stays valid at the provider until it expires or you revoke it there. The same happens
when the configured provider is not known to have issued the token (see
[Connections and their issuer](#connections-and-their-issuer)).

### Connections and their issuer

A connection belongs to one user of one provider. Another provider may give the same `sub` to someone else, so
AgentFlow records the verified issuer with each new connection, without a trailing `/`. While another issuer is
configured, such a connection:

- is not listed by `GET /api/v1/agent-mcp-connections`, and removing it there returns `404`;
- does not work: the MCP server answers `invalid_token`, and agents do not run for it;
- is not renewed: the MCP client gets `invalid_grant`. The connection is kept, so it works again once the old issuer
  is restored, if the client still has its refresh token and that has not expired;
- never has its stored refresh token sent to the configured provider. When the MCP client itself ends the connection,
  AgentFlow deletes the token without revoking it at any provider.

Connections made before AgentFlow recorded the issuer stay in place without one. AgentFlow does not guess it. It records
the issuer when the MCP client next renews, after the configured provider has accepted the connection's stored refresh
token and returned a token for the same user. If the provider rejects that refresh token, the connection ends and the
user signs in again. Until the issuer is recorded:

| Settings | The connection works | The user sees it in their list and can remove it |
|---|---|---|
| `AGENT_MCP_AUTH0_*` | yes | yes |
| `AGENT_MCP_OIDC_*` | yes | no, not until its MCP client next renews |

With `AGENT_MCP_AUTH0_*`, a connection whose access tokens name another trusted issuer never records one, and stays in
the first row.

### Migrating from `AGENT_MCP_AUTH0_*`

The `AGENT_MCP_AUTH0_*` settings keep working unchanged, with the `/oauth/callback/auth0` callback, until they are
removed in a later release. While any are set, the API logs one `agent_mcp.oauth.config_deprecated` warning at startup.

| Deprecated | Replacement |
|---|---|
| `AGENT_MCP_AUTH0_ISSUER` | `AGENT_MCP_OIDC_ISSUER`, with the same value |
| `AGENT_MCP_AUTH0_CLIENT_ID` | `AGENT_MCP_OIDC_CLIENT_ID` |
| `AGENT_MCP_AUTH0_CLIENT_SECRET` | `AGENT_MCP_OIDC_CLIENT_SECRET` |
| `AGENT_MCP_AUTH0_AUDIENCE` | `AGENT_MCP_OIDC_AUDIENCE` |

1. **Before you change any setting**, add `{AGENT_MCP_PUBLIC_BASE_URL}/oauth/callback/oidc` to the web client's allowed
   callback URLs at the provider. Keep the old URL until the change is deployed everywhere. Each configuration accepts
   only its own callback, so without this step every new sign-in fails.
2. Make sure the issuer is a trusted user issuer or the static-key issuer. With `AGENT_MCP_OIDC_ISSUER` the API does not
   start otherwise. The `iss` of the provider's access tokens must be that issuer too: `AGENT_MCP_OIDC_*` refuses a
   token that names another one, which blocks new sign-ins and ends such a connection when its MCP client renews.
3. Replace all the `AGENT_MCP_AUTH0_*` variables in one change. Setting variables from both families fails startup
   naming them, and an empty variable counts as set.

Other existing connections keep working when the issuer and client stay the same. MCP access tokens issued by an older
AgentFlow version do not record the issuer, and `AGENT_MCP_OIDC_*` refuses those: an MCP client that holds a refresh
token renews by itself, and for any other client the user signs in again. To avoid that, upgrade first and change the
settings once `AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS` has passed. With another client at the same provider, users may have
to sign in again.

After the change, an idle connection that does not record its issuer still works, but it is missing from the user's
list, and they cannot remove it there, until its MCP client next renews
([Connections and their issuer](#connections-and-their-issuer)).

### Moving to another provider

Every user signs in again after a move. MCP access tokens and connections record the issuer the user signed in at, and
AgentFlow refuses them while another issuer is configured
([Connections and their issuer](#connections-and-their-issuer)).

The same provider under a new issuer URL, such as a new custom domain, counts as another provider. Connections that
recorded the old issuer need a new sign-in, or the old issuer setting restored.

A connection that records no issuer is not protected this way. When its MCP client renews, AgentFlow sends its stored
refresh token to the **new** provider. With the deprecated `AGENT_MCP_AUTH0_*` settings it also counts as the new
issuer's: the user with the same `sub` there can see it, and can remove it, which also sends its refresh token to the
new provider. Those settings also accept an MCP access token that records no issuer until it expires. So:

1. **Finish the upgrade everywhere first**, to a version that records the issuer. An older instance neither records nor
   checks it.
2. **End old sessions before the move.** Have users disconnect their MCP clients, or revoke the old client's refresh
   tokens at the old provider. After the move AgentFlow can no longer revoke them there.
3. If connections without an issuer remain, change `AGENT_MCP_TOKEN_SECRET` in the same deployment as the issuer. This
   ends every MCP connection, so no MCP client can make AgentFlow send a stored refresh token. MCP clients that
   registered themselves (`/oauth/register`) must then be removed and added again. With `AGENT_MCP_AUTH0_*` this step
   is not enough: the connections stay listed for the user with the same `sub` at the new issuer, so end them in step 2.

This query counts the connections without an issuer in a tenant database. It includes expired connections and sign-ins
that were started but never finished, so it may not reach zero:

```sql
SELECT count(*) FROM agent_mcp_grants
WHERE login_issuer IS NULL AND revoked_at IS NULL AND upstream_refresh_token_encrypted IS NOT NULL;
```

## Startup checks

The API refuses to start when:

- an issuer entry, `AGENTFLOW_AUTH_TENANT_CLAIM` or `AGENTFLOW_AUTH_DEFAULT_TENANT` is invalid;
- a deprecated variable and its replacement are both set (see [Migrating from `AUTH0_*`](#migrating-from-auth0_)), or
  variables from both `AGENT_MCP_OIDC_*` and `AGENT_MCP_AUTH0_*` are;
- an issuer in an `AGENTFLOW_AUTH_*` list also belongs to another verifier: `AUTH_SERVICE_ISSUER`,
  `AGENTFLOW_RUNTIME_SESSION_ISSUER` (or the built-in `agentflow-runtime`), or `AGENT_MCP_PUBLIC_BASE_URL`. The same
  issuer may appear in both the user and M2M lists, with `machine_when`;
- `AGENTFLOW_AUTH_STATIC_*` is incomplete, sets both a secret and a public key, or holds a key that does not fit its
  algorithm: a secret under 32 bytes, a public key or certificate as the secret, a private key as the public key, or
  another key type;
- a static secret equals `AGENTFLOW_RUNTIME_SESSION_SECRET` or `AGENT_MCP_TOKEN_SECRET`;
- `AGENTFLOW_AUTH_STATIC_ISSUER` also belongs to any other verifier, including the deprecated `AUTH0_*` lists;
- `AGENTFLOW_AUTH_STATIC_*` is set together with an admin authentication provider (`AGENTFLOW_ADMIN_AUTH_PROVIDER`);
- a machine authentication provider (`AGENTFLOW_MACHINE_AUTH_PROVIDER`) is selected together with trusted M2M issuers;
- custom admin and machine authentication providers are both selected, and the machine provider does not define
  `supports`;
- `AGENT_MCP_SERVER_ENABLED` is `true` and a required [agent MCP sign-in](#agent-mcp-sign-in) setting is missing or
  invalid;
- `AGENT_MCP_SERVER_ENABLED` is `true`, no admin authentication provider is selected, and `AGENT_MCP_OIDC_ISSUER` is
  neither a trusted user issuer nor `AGENTFLOW_AUTH_STATIC_ISSUER`. `AGENT_MCP_AUTH0_ISSUER` is checked the same way
  when `AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS` is set, or when `AGENTFLOW_AUTH_STATIC_*` is set without the deprecated
  `AUTH0_USER_TRUSTED_ISSUER_AUDIENCES`;
- a production-like environment has no trusted user issuers (unless it has a static-key issuer or an admin
  authentication provider), or no trusted M2M issuers while `AGENTFLOW_LEGACY_M2M_AUTH_ENABLED` is `true` (unless it
  has a machine authentication provider).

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

Code that imports `agentflow_core.app.middleware.auth0_middleware` still works and gets a `DeprecationWarning`. Extensions import
`get_current_principal`, `get_current_user`, `security` and `AuthenticatedPrincipal` from `agentflow_core.app.extension_api`.
