# Principal Identity Migration

AgentFlow principal IDs are derived from verified authentication facts:

```text
afp:v1:<kind>:<base64url(provider)>:<base64url(issuer)>:<base64url(subject)>
```

Base64url segments omit `=` padding. `kind` is `human`, `service`, or `system`.
The format is deterministic and reversible; AgentFlow does not allocate a
separate billing identity.

## Deployment Contract

This is a hard identity cut. Before deploying code that emits `afp:v1` IDs,
each installation must map every historical unqualified user ID to its verified
provider, issuer, subject, and kind. That mapping cannot be inferred safely from
the old string: two issuers may use the same subject, and a service may share a
subject with a human.

Apply the verified mapping transactionally to every principal-owned column,
including conversation ownership/grants/state, settings, memories, prompts,
artifacts, integrations, goals, jobs, budgets, usage events, audit rows, and
pending usage outbox payloads. Reject duplicate canonical targets before
updating unique or primary-key columns. Do not trim or guess malformed values;
quarantine them for operator review.

Migration `0123_scheduled_wakeup_principal_identity` executes this cutover in
each tenant database. Installations with legacy rows must provide either an
exact `AGENTFLOW_PRINCIPAL_MIGRATION_MAP_JSON` object or all three homogeneous
legacy facts: `AGENTFLOW_LEGACY_PRINCIPAL_PROVIDER`,
`AGENTFLOW_LEGACY_PRINCIPAL_ISSUER`, and
`AGENTFLOW_LEGACY_PRINCIPAL_KIND`. The migration inventories relational and
principal-bearing JSONB state, updates only inventoried identity paths (never
arbitrary matching JSON strings), rejects unmapped or malformed IDs, rejects
ambiguous/colliding canonical targets before updates, and is a no-op on rerun.
The exact and homogeneous forms are mutually exclusive. An explicitly empty
exact-map value is invalid rather than equivalent to an unset variable, and
each identity object must contain exactly `provider`, `issuer`, `subject`, and
`kind`.
The homogeneous form is appropriate only when every historical ID in that
installation came from the same verified issuer and principal kind.

Drain active LLM reservations before cutover because Redis reservation keys are
keyed by principal ID and are intentionally not rewritten from unverified
historical strings. Deploy the host application's user-exchange change and AgentFlow in
one coordinated window, then verify that newly issued tokens and persisted rows
use the same canonical ID.

Migration `0123` also marked its then-existing scheduled wakeups `system`
funded because their initiating identity was not persisted and could not be
reconstructed. Migration `0167` removes that retired table.

## Required Token Claims

- Direct OIDC/Auth0 tokens: verified `iss` and `sub`.
- Auth-service user exchange: signed `actor_user_id`, `actor_provider`, and
  `actor_issuer` when acting on behalf of a human.
- Runtime sessions: signed `principal_provider`, `principal_issuer`,
  `principal_subject`, and the matching canonical `user_id`.
- Machine tokens: verified tenant claim; `x-agentflow-tenant` (or `snc-tenant`)
  is optional and, when supplied, must match the signed claim.

Tenant administrators are authorized exclusively from signed
`agentflow:admin` permissions for both user and machine principals. Customer
extensions may register a compatibility provider selection during deployment
cutover; it must not weaken the signed-permission requirement.

## Tenant-Setting Capabilities

Verified user and machine principals may receive narrower tenant-setting
authority without `agentflow:admin`:

| Scope | Authority |
|---|---|
| `agentflow:branding:write` | Update, regenerate, or reset the brand profile and update tenant brand assets |
| `agentflow:agent-identity:write` | Set or clear tenant agent display-name overrides |

`agentflow:admin` and hierarchical wildcards such as `agentflow:*` remain
authoritative fallbacks. These scopes never select a tenant: the verified
token's tenant binding continues to drive database routing. Runtime auth
exchange responses expose the same decisions as `canManageBranding` and
`canManageAgentIdentity` while preserving the existing capability keys.
