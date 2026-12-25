# MCP integration review

## S1: SDK 2 and both protocol eras

The implementation pins `mcp==2.3.0`, `httpx2==2.16.0` and `httpcore2==2.16.0`,
with `mcp-types==2.3.0` in the lockfile. Existing OAuth HTTP stays on HTTPX 1.
Both generations share the public-address socket policy: fresh DNS validation,
numeric-address dialing, original TLS hostname, no environment proxies, and no
redirects. The response hook rejects redirects before SDK redirect handling.

Explicit discovery negotiates the modern protocol and falls back to legacy
initialize only for a supported legacy rejection. Tool calls use the raw SDK
request path, preserving approved schemas and preventing automatic rediscovery,
HEADER_MISMATCH retries or MRTR. Ambiguous failures never authorize execution
replay. Only an attributed HTTP 404 on an established legacy session permits one
reinitialize and replay. Dynamic parameter headers come from the approved schema
and cannot replace credential or protocol headers.

Modern cache hints schedule bounded background refresh; public cache hints never
widen a user's grant or the authorization staleness cutoff. Nullable migration
0444 adds the per-grant refresh deadline. The hosted server preserves per-agent
identity, instructions and consent filtering in legacy initialize and modern
discovery. Canonical persisted result keys and native media replay are retained.

See `docs/mcp-sdk2-contracts.md` for the boundaries, migration/rollback behavior
and the actual HTTP, database, socket and negative-mutation regression coverage.
Prompts, elicitation, Tasks and MCP Apps additions remain excluded.

Sources: [SDK package](https://pypi.org/project/mcp/2.3.0/),
[SDK releases](https://github.com/modelcontextprotocol/python-sdk/releases/tag/v2.3.0),
[2026-07-28 changes](https://modelcontextprotocol.io/specification/2026-07-28/changelog).

## Delivered scope and adoption order

The working implementation covers C1–C8; O1–O8 within the revised existing-client scope;
T1–T3; S1–S5, S7 and S8; and the integration-directory, generic cards,
member connection, Add, follow-up, preflight and unattended-attention work I1–I10.
T5 already has deterministic ordering and did not need another sort.

The SPA accepts both legacy connection errors and the new integration-action contract.
Adopt that SPA before Core. Core removes the retired credential-scope API fields and
migration 0439 drops the corresponding columns: old Core processes must be drained
before applying that migration. Existing credentials, imported tools and assignments
are retained. Grant-scope migration 0440 snapshots each exposure's currently enabled
capabilities; enabling agent runs later does not widen existing grants.

The TypeScript SDK change adds `integration_action` to the strict timeline event
contract. Publish and adopt it through the SDK integration release workflow before
using the new event through strict SDK timeline consumers. No package has been
published or consumer dependency changed in this working implementation.

I11 is implemented in a separate post-Core SPA worktree and prepared as
`review-artifacts/mcp-post-core-cleanup.patch`, to apply only after Core adoption. It removes the legacy parser, card, manual Continue path
and their superseded tests. The Connections availability endpoint remains used by
Settings. Applying this cleanup in the SPA-first change would break older Core.

## Architecture decisions

S6 keeps distinct names for distinct contracts: catalog is the server's discovered
definitions, access is the user's OAuth subset, visibility is the calling agent's
filtered runtime surface, and projection is the persisted access-refresh lifecycle.
A blanket rename would conflate these boundaries; the new contracts and documentation
use catalog and access explicitly rather than adding another synonym.

S6 does not receive a blanket rename. The server catalog, a user's access subset,
background projection refresh and effective runtime visibility are distinct contracts
in the current implementation. Collapsing their names would hide ownership and
freshness boundaries. The new directory and APIs use catalog for discovered definitions
and access for the user-authorized subset; existing refresh machinery keeps its name.

S3 consolidates actual code exchange, refresh, revocation, client authentication, PKCE
URL assembly and signed tenant-state validation in `agentflow_core/oauth`. Existing
family wire formats, key purposes, encrypted rows and refresh ownership fences are
preserved. Family state tables remain separate because their transaction and
completion lifecycles differ; a unified nullable table would retain both state
machines while adding a risky data migration. See `docs/oauth-client-core.md` for
these contracts and historical-state regression proof.

S6's proposed global rename was not applied: a server catalog, a user's discovered
access subset, and an agent's effective tool visibility are distinct sets. Keeping
these names preserves the authorization distinctions. S5 retains exception classes
where they carry different recovery or user-action contracts; dead wrappers and
ignored parameters have been removed.

T4 remains entirely postponed, including measurement. N1–N4 remain excluded. N5 has
no concrete subscription consumer in either plan. N6's optional aggregator job was
not added: no aggregator/trust source or curation workflow is specified. Asana and
HubSpot catalog metadata was refreshed from official metadata; this does not claim
authenticated provider qualification.

## Verification limits

The full real-agent journey uses a disposable database, a synthetic external HTTP
MCP server and a real model. It proves durable offer → explicit Add → outbox worker
→ fresh agent → document lookup → answer. It does not qualify real vendor OAuth
applications or production deployment. Browser card inspection uses real Vue
components with synthetic entries. Production rollout and external-client changes
are outside the authorized working-tree implementation.
