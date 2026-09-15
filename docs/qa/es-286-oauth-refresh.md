# ES-286: capability-aware MCP OAuth recovery

## Scope

Expired, nonrefreshable connections must ask users to reconnect instead of
remaining Connected while tools disappear. Refresh-capable connections must
continue refreshing automatically. Missing capability metadata and transient
failures are not proof that a grant is revoked.

Core honors explicit `grant_types_supported` and saves an encrypted capability
snapshot. Older grants resolve missing metadata under the existing refresh lock,
bounded to five seconds, with grant-ID-fenced persistence. Metadata failure
preserves the existing refresh path; omission stays unknown. Nonrefreshable tokens
remain usable until actual expiry, not just the proactive refresh window.

Runtime, conversation-start projection refresh, manual discovery and the worker
use this expiry handling. Connection summaries report expired nonrefreshable
grants as `needs_reauth` using a read-only, set-based query: no write-on-GET or
metadata request per listed connection. Rotation/reconnect fencing is preserved.
No migration, new public SDK field, or ES-266 funding change is included.

The companion customer-chat branch owns the reconnect button/copy and refreshing
status in an already-open chat. Backend tests alone do not prove that visible UX.

## Provider evidence and limits

The affected public metadata:
https://admin-cousteau.dev.marianatek.ai/.well-known/oauth-authorization-server

```json
{
  "issuer": "https://admin-cousteau.dev.marianatek.ai",
  "token_endpoint": "https://admin-cousteau.dev.marianatek.ai/oauth/token",
  "grant_types_supported": ["authorization_code"],
  "token_endpoint_auth_methods_supported": ["none"]
}
```

This proves refresh is **not advertised**, not that the implementation cannot
support it. The correlated local refresh returned HTTP400 `invalid_request`;
that error alone does not establish the provider's internal cause. Ask the MCP
builders whether refresh is intentionally unsupported or metadata is incomplete.

Manual reconnect on September 5 at 19:24 Eastern restored a real
`mcp_mt_mcp_studio_list_users` call in deployed Xplor. That is reconnect recovery,
not automatic-refresh-through-expiry proof. The unrelated local fake OAuth server
supports refresh and is not evidence about the MT implementation.

## Controlled verification

Use an isolated Python 3.11 environment from this checkout:

```sh
python -m pytest -q tests/unit/framework/test_mcp_oauth_flow.py tests/unit/framework/test_mcp_token_refresh.py tests/unit/framework/test_mcp_token_refresh_worker.py tests/unit/framework/test_mcp_runtime.py tests/unit/framework/test_mcp_projection_refresh_worker.py tests/unit/endpoints/test_mcp_endpoint.py --no-cov
ruff check .
ruff format --check .
```

253 focused tests passed. The integration test below requires `DATABASE_URL`
pointing to disposable PostgreSQL. It exercises production summary/worker queries
through a connection-local temporary table and verifies reads do not change status:

```sh
python -m pytest -q tests/integration/test_mcp_oauth_expiry_queries.py --no-cov
```

The implementation agent also proved three negative mutations: ignoring capability
at creation, suppressing reconnect-required summaries, and removing the expiry
guard. Source hashes matched after restoration. These checks are not live-provider
or browser proof.

## Exact-composition QA

1. Record core, extensions, customer-chat, admin and SDK/UI revisions. Confirm
   the API loaded this follow-up, not earlier diagnostic-only
   `139b719fd384a634f625d268a10411c0fe2b5a8c`.
2. Use Xplor extensions main for incident-only QA, without unmerged ES-266 work.
   Preserve real tenant data and credentials. Use disposable grants for forced
   expiry/rejection tests; never run broad tests against the active QA tenant.
3. Exercise the matrix below through conversation discovery, direct execution,
   manual discovery and background overlap.
4. Verify settings shows **Reconnect required**, explanatory text and a
   **Reconnect** action. Finish an affected turn in an already-open chat and
   verify the warning updates without a full reload. Switch user/account scope
   and confirm late responses cannot restore another scope's warning.
5. Reconnect and make an approved read-only MCP request plus follow-up. Record a
   real tool invocation, timestamp and request ID, not just a hello or green badge.
6. Validate natural expiry against MT separately from the fake refresh-capable
   server. Repeat shared OAuth regression with Syncly extensions main and matching
   UI/SDK, including ordinary chat and an approved MCP read.

| Scenario | Expected result |
| --- | --- |
| Explicit authorization-code-only provider, valid token | Usable; no refresh POST or premature reconnect. |
| Same provider, actual expiry | Reconnect required; no expired bearer sent. |
| Refresh-capable provider | Automatic refresh and rotation continue. |
| Omitted metadata / older grant | Preserve working refresh; no blanket reconnection. |
| Metadata outage | Preserve grant and existing refresh path; do not persist a guess. |
| Definitive invalid_grant | Existing fenced reconnect-required transition. |
| Transient invalid_request / other nondefinitive rejection | Safe diagnostic; do not destroy the grant. |
| Concurrent calls within expiry skew | Still-valid nonrefreshable tokens remain usable. |
| Reconnect races with old refresh | Old work cannot overwrite the new grant/projection. |
| Another user/tenant fails | No exposure or removal of this user's tools. |

## Release and monitoring

Keep source tests, browser composition, hosted CI, deployment and live proof
separate. Keep the ticket open until required composition/provider checks pass.
No deployment authority is conveyed by this document or PR.

After separately approved deployment, Alec/QA should monitor one natural token
lifetime plus the next worker cycle. Correlate `mcp.oauth.refresh_rejected`,
`mcp.oauth.capability_unavailable`, `mcp.oauth.refreshed` and
`mcp.projection.refresh_failed` with request IDs. Expect refresh-capable providers
to recover silently and expired nonrefreshable connections to offer reconnect.

Repeated rejection loops, cross-user status leakage, failed post-reconnect reads,
or loss of working refresh are stop/rollback signals. Never log provider bodies,
descriptions, headers or credential payloads.
