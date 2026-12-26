# Extension authoring API v2

The supported authoring imports live under `agentflow_core.extensions.api`, grouped by capability. Installation descriptors
and contribution registration use `agentflow_core.extensions`; trusted HTTP adapters use `agentflow_core.app.extension_api` and
`agentflow_core.app.extension_artifacts`. The plugin-provider implementation packages are not a second registration API for extension
authors. Pass `setup=setup` to `AgentFlowExtension` and declare contributions inside the synchronous
`setup(af: AgentFlowAPI)` callback. The descriptor defaults to `api_version=2`. Core rejects unsupported versions
before registration.

The public API includes the following contracts.

- Agent, tool, prompt, artifact and mention declarations, runtime context and explicit implementation registration.
- Turn steps: `Agent(turn_steps=...)` takes a `TurnSteps` subclass that can observe or replace a turn's model call,
  tool dispatch and final transcript write. Each step receives a frozen request (`ModelTurnRequest`,
  `ToolCallsRequest`, `FinalTranscriptRequest`) and `default`, the agent's own implementation; `ChatTurnResult`,
  `LLMCallOverrides` and `RuntimeContextInvariants` come from the same module.
- Current-tenant artifact catalog reads that acquire their own database and preserve invocation/catalog authority.
- Verified principal/request context, client dependencies, approval metadata, result summarizers and `AppliesWhen`.
- Model capability/configuration/schema helpers, local token estimation, tenant/task model resolution and dispatch.
- Diagnostic redaction, read-only correlation, metrics and spans.
- Requester-scoped integration availability/shared grants, exact manifest and probe registration reads, and trusted
  installation external-key resolution. Probe lookup does not expose the mutable registry or credential values.
  Installation composition declares host capabilities with `register_shared_integration_requirement`; runtime adapters
  call `resolve_shared_integration_grant(provider_id)`. The first lookup resolves all declared providers in one
  requester-scoped host call; later lookups share that request cache. Undeclared providers fail explicitly.
- Explicit tenant context and tenant-scoped SQLAlchemy sessions.
- Coded HTTP errors: `agentflow_core.app.extension_api` exports `ApiError`, `ErrorCode` and `define_error_code(extension_id, name,
  *, description)`, which registers `"<extension_id>.<name>"` once. See [API errors](api-errors.md).
- Exact field validators, the existing research bare-domain contract, `xml_attr`, communication draft attachment
  content, and `MAIN_AGENT_NAME` for declaring the configured main agent's parent relationship.

The domain validators now have a generic validation owner rather than importing a tool implementation package. Their
existing semantics, including the declared lowercase bare-domain schema and accepted domain handling, are preserved.
The unpublished grant facade now follows the adopted singular resolver and composition-time declaration contract;
its removed plural candidate name has no compatibility alias. Core's internal file layout and arbitrary
methods on returned host objects do not become public merely because a supported facade uses them.

## Tenant and administration helpers

- `agentflow_core.extensions.api.validation.require_tenant_name(name: str) -> str` returns the unchanged database
  name or raises `ValueError`. Use 1–63 lowercase ASCII letters, digits, hyphens or underscores, starting with a
  letter or digit. Validation grants no access.
- `agentflow_core.extensions.api.persistence.bound_tenant_session()` is an async context manager yielding an
  SQLAlchemy `AsyncSession`. It raises `RuntimeError` without an explicit task tenant, even with standalone
  configuration. Use it inside an authorized tenant binding and close it before changing tenants.
  Use `async with bound_tenant_session() as session, session.begin():` for a transaction. Existing
  `get_async_session()` retains standalone fallback.
- `agentflow_core.extensions.api.persistence.extension_migration_schema(extension_id: str) -> str` returns the
  schema name Core assigns to that extension's migrations. Use it for extension-owned table metadata.
- Await `agentflow_core.app.extension_api.require_tenant_admin_principal(current_principal, detail=...)` with a verified
  `AuthenticatedPrincipal` and a denial message. It returns `None` on success and raises HTTP 403
  (`TENANT_ADMIN_REQUIRED`) on denial. It uses Core's existing admin permission and development bypass rules.
  Check tenant membership and selected scope separately.

## Version and adoption contract

Optionally declare `requires_core=">=0.17"` on `AgentFlowExtension`. See the
[compatibility policy](compatibility.md#extension-contract) for warning behavior and older host limitations.

Core accepts only extension API version 2. Additive symbols do not require a major bump;
consumers still need a Core release that actually supplies them. Breaking public names or semantics require a new API
version, a documented consumer migration and explicit compatibility qualification.

The source changes and unpublished wheel qualification do not update a consumer's committed package pin or prove
adoption. Prepare the compatible consumer changes against the exact candidate; publish/select an immutable shared Core
release and update a consumer pin only through its authorized release process. Do not infer compatibility from the
descriptor's API version alone, numeric package version ordering, or an optional-import fallback.

## Curated authoring versus advanced host integration

Ordinary authored agents, tools, prompt builders, resolvers and artifact schemas should use the capability modules.
A tool reads and stores attachment bytes through `agentflow_core.extensions.api.attachments`, which binds storage to the
current tenant and agent. `agentflow_core.extensions.api.evals` exposes the business-egress guard and active evaluation
environment; `agentflow_core.extensions.api.host.host_config()` exposes typed, read-only host settings.

A trusted installation may also compose advanced host services: multi-resource artifact transactions, attachment
ingestion pipelines, fixture-engine isolation, provisioning locks, shared caches, query/rendering engines or
complete model/prompt workflows. Those dependencies are private and need explicit paired qualification when Core
changes; exposing every internal class would freeze the implementation instead of establishing a useful API.

An advanced host extension records each retained private dependency by production file, module, symbol and reviewed reason.
Its default-deny import ratchet checks actual public `__all__` exports, forbids new private sites, and requires removing
stale exceptions. Historical migration imports are preserved separately. This is an explicit remaining advanced-host
boundary, not a claim that every consumer import has migrated to the public API.

## Qualification

The runnable example exercises the normal descriptor and tenant convergence path against PostgreSQL. An advanced host consumer
exercises actual registration, prompt builders, schema/field behavior, integration ownership, provisioning and content
discovery against an unpublished installed wheel. Negative import mutations must fail the consumer ratchet. Public
symbols and version rejection are checked separately from source-only import inspection.

These are local package/composition checks. They do not publish a release, move a pin, migrate a hosted tenant, or
establish a deployed image or live consumer adoption.
