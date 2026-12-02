# MCP credential ownership and initial approvals

Credential ownership comes only from `auth_type`: OAuth uses the calling user's grant,
static headers use the tenant credential, and unauthenticated servers use no credential.
There is no configurable credential-scope policy on servers, catalog entries, or imported tools.

Migration 0439 removes redundant server scope columns and the retired policy key from
canonical `tools.configuration.mcp`. It preserves credential rows, ciphertext, grant IDs,
agent assignments, tool availability and approval settings. Runtime tools load their current
definition from the canonical catalog; stored conversation history and immutable LLM request
snapshots are not rewritten. Downgrade reconstructs the old derived fields and policies.

The column removal is marked **not backward compatible**: coordinate the Core rollout so
old application workers do not execute against the contracted schema. Ship the SPA changes
accepting both response shapes and omitting the retired import field before this Core change.
No tenant database should be reset or stamped.

New imports may skip approval when `readOnlyHint` is exactly true and `destructiveHint`
is absent or exactly false. These hints are trusted only for exact curated name/endpoint/auth
matches, or after an administrator explicitly enables the server's `trust_read_only_hints`
setting (default false). Custom servers otherwise require approval. Changing the switch or
rediscovering never rewrites existing tool-level or per-agent approval overrides. Changed
remote hints are part of the definition digest and follow the normal re-review contract.

Migration 0440 snapshots legacy MCP grants to `agentflow:read`, adding `agentflow:run` only
where the exposure currently enables `ask_agent`, and preserves `offline_access`. Existing
legacy access tokens use that persisted snapshot. Current tools remain available; later
exposure changes cannot widen an existing read-only grant. Downgrade retains this snapshot
rather than erasing the consent distinction.
