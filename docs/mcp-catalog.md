# MCP Catalog Curation

AgentFlow's MCP quick-install catalog is intentionally narrower than the public MCP ecosystem.
An entry is installable only when it fits the current backend contract:

- public HTTPS Streamable HTTP endpoint with a concrete path
- no local stdio, npm, uvx, desktop, or third-party proxy requirement
- auth is one of AgentFlow's supported MCP auth types: `none`, `static_headers`, or backend-owned OAuth
- endpoint validation remains strict; catalog entries must not add credentials in query strings or private URLs

`blocked` means the provider may become compatible after a targeted backend/catalog contract addition.
`unsupported` means the provider's current MCP offering is outside the runtime contract.

MCP and OAuth connections validate DNS at the socket boundary and connect only to the vetted public IP addresses.
The original hostname remains the HTTP origin and TLS certificate identity. Environment HTTP/SOCKS proxy settings
are not used: a proxy must not substitute its own destination resolution for this public-network policy.
Installation certificate roots configured through `SSL_CERT_FILE` / `SSL_CERT_DIR` remain supported.

Catalog entries live as one YAML file per provider under `framework/mcp/catalog_manifests/`.
The Python registry loader validates every file into the typed catalog model at import time, including filename/id
matching, required fields, endpoint shape, auth type, and installable vs non-installable status constraints.
Catalog icons are provider favicon HTTPS URLs, not generic symbolic icons.
The public API exposes `catalog_id` as the install slug. It matches the provider slug today, but it remains a catalog
identifier so future provider variants can be added without overloading installed server IDs.

## Remote schemas and refresh

MCP input fields keep their exact remote JSON names, including leading underscores. Arguments are validated against
the server's JSON Schema without conversion to Python model fields, type coercion, or injection of optional defaults.
Discovery rejects an invalid catalog before importing or assigning tools and reports all invalid tools together.

Input and output validation resolve references only within the supplied schema, including local `$defs` and embedded
`$id` resources. External schema documents are never fetched. Discovery may retain an unresolved reference, but
execution rejects arguments or output that require it with the corresponding schema validation error. Runtime owns
output validation; the transport sends the SDK's typed `tools/call` request without its implicit schema discovery.

Initialization and all `tools/list` pages share the client's configured `read_timeout_seconds` discovery budget
(300 seconds by default). Expiry or a failed later page rejects the whole discovery; no partial catalog is published.
Transport cleanup still runs after cancellation.

Discovery refresh updates imported input/output schemas and their digests in place. It preserves tool IDs, user labels,
approval settings, enablement, credential policy, and agent assignments. A server-wide discovery marks missing tools
unavailable and excludes them from the runtime and Tools catalog; it retains their records so rediscovery can restore
the same IDs. OAuth discovery merges observed definitions and replaces only the current user's access projection:
absence from one user's results does not remove another user's tools.

Regression coverage protects underscore fields through execution and approval edits, durable schema reconciliation,
removed-tool filtering, repeat refresh, concurrent user edits, rollback, and delete/re-add without duplicate tools.

## Candidate Validation

| Vendor | Official source URLs | Endpoint URL | Transport | Auth type | Fits current models | Secretless smoke test | Risk / read-write notes | Status |
|---|---|---|---|---|---|---|---|---|
| Linear | https://registry.modelcontextprotocol.io/v0/servers?search=linear, https://linear.app/docs/mcp | `https://mcp.linear.app/mcp` | Streamable HTTP | OAuth | Yes | OAuth metadata yes; tool discovery returns 401 without credentials | High: registry scopes include read/write; keep approvals required | supported |
| Datadog | https://registry.modelcontextprotocol.io/v0/servers?search=datadog, https://docs.datadoghq.com/bits_ai/mcp_server/ | `https://mcp.datadoghq.com/api/unstable/mcp-server/mcp?toolsets=apm,llmobs` | Streamable HTTP | OAuth | Yes | OAuth metadata yes; tool discovery returns 401 without credentials | High: observability actions can be broad; catalog limits default toolsets | beta |
| Notion | https://registry.modelcontextprotocol.io/v0/servers?search=notion, https://developers.notion.com/docs/mcp | `https://mcp.notion.com/mcp` | Streamable HTTP | OAuth | Yes | OAuth metadata yes; tool discovery returns 401 without credentials | Medium: workspace content access, possible mutations depending grant | supported |
| Atlassian | https://registry.modelcontextprotocol.io/v0/servers?search=atlassian, https://support.atlassian.com/rovo/docs/setting-up-ides/ | `https://mcp.atlassian.com/v1/mcp/authv2` | Streamable HTTP | OAuth | Yes | OAuth metadata yes on `authv2`; the older `/v1/mcp` endpoint did not advertise OAuth metadata | High: Jira/Confluence actions can mutate project data | beta |
| Figma | https://registry.modelcontextprotocol.io/v0/servers?search=figma, https://github.com/figma/mcp-server-guide, https://help.figma.com/hc/en-us/articles/32132100833559-Guide-to-the-Dev-Mode-MCP-Server | `https://mcp.figma.com/mcp` | Streamable HTTP | OAuth | Yes | OAuth metadata yes; tool discovery returns 401 without credentials | Medium: primarily design context; Figma guide marks MCP beta | beta |
| Asana | https://registry.modelcontextprotocol.io/v0/servers?search=asana, https://developers.asana.com/docs/integrating-with-asanas-mcp-server | Not installed by catalog | Streamable HTTP | OAuth | Endpoint shape fits, but quick install lacks pre-registered OAuth app capture | No catalog discovery without configured OAuth app | High: task/project tools are write-capable | blocked |
| Amplitude | https://registry.modelcontextprotocol.io/v0/servers?search=amplitude, https://amplitude.com/docs | `https://mcp.amplitude.com/mcp` | Streamable HTTP | OAuth | Yes | OAuth metadata yes; tool discovery returns 401 without credentials | High: OAuth scopes include read/write and offline access | supported |
| HubSpot | https://registry.modelcontextprotocol.io/v0/servers?search=hubspot, https://developers.hubspot.com/ | Not installed by catalog | Streamable HTTP | OAuth | OAuth metadata was reachable, but DCR is not advertised and official endpoint docs are incomplete | OAuth metadata yes; install blocked before discovery | High: CRM tools are tenant-sensitive and likely write-capable | blocked |
| Metabase | https://registry.modelcontextprotocol.io/v0/servers?search=metabase, https://www.metabase.com/docs | Requires tenant host: `https://{metabase_host}/api/mcp` | Streamable HTTP | Static headers | Manual concrete URL fits; catalog cannot install templated host today | No, requires tenant URL and credentials | Medium: mostly analytics reads, token permissions vary | blocked |
| PostHog | https://registry.modelcontextprotocol.io/v0/servers?search=posthog, https://posthog.com/docs | `https://mcp.posthog.com/mcp` | Streamable HTTP | Static headers | Yes | OAuth metadata probes, but registry contract is bearer PAT; tool discovery returns 401 without token | High: personal API key can include read/write operations | supported |
| Unleash | https://registry.modelcontextprotocol.io/v0/servers?search=unleash, https://github.com/Unleash/unleash-mcp | None | stdio/local package | Unsupported | No | No hosted endpoint to probe | High: feature flag changes are production-sensitive | unsupported |
| Snowflake | https://registry.modelcontextprotocol.io/v0/servers?search=snowflake, https://github.com/Snowflake-Labs/mcp | None | stdio/local package | Unsupported | No | No hosted endpoint to probe | High: SQL/warehouse access; AgentFlow already has native SnowflakeAgent guards | unsupported |

## X (Twitter) public queries

The `x_api` catalog entry uses X's official hosted API MCP at `https://api.x.com/mcp`, classified as a
core-supported integration through the existing generic MCP runtime. Authenticated discovery and funded public-post retrieval have been verified; the entry remains beta.
The separate `https://docs.x.com/mcp` server searches developer documentation, not public posts.

1. Sign in to the [X Developer Console](https://console.x.com/) with the account that should own the app.
2. Complete developer enrollment and create a dedicated app. Review X's current API pricing and credit requirements
   in the console before funding it.
3. Obtain the app-only Bearer token from the app's **Keys and tokens** page.
4. Install **X (Twitter)** from AgentFlow's MCP catalog and save a tenant-scoped static header named
   `Authorization` with value `Bearer <app-only token>` using the existing credential form. Do not put tokens in
   the endpoint URL or commit them to source control. The existing native X integration credential field does not
   automatically populate MCP server credentials.
5. Discover the remote tools, import the desired public-read tools, and assign them to the test agent.
6. Run a small public-post search, such as `from:XDevelopers`, using the discovered tool's exact schema. Verify
   returned post IDs and URLs. Authentication success alone does not prove search entitlement or credit availability.

App-only tokens allow public reads without a local bridge or user OAuth. Discovery also lists user-context
and mutation tools; import only the public-read tools needed by the agent. This entry does not enable account
mutations, bookmarks, or other user-context actions. Those require a separate OAuth integration. See the
[official X MCP setup](https://docs.x.com/tools/mcp) for the distinction.

On 2026-10-19, AgentFlow authenticated with an app-only token and validated 76 definitions from `xmcp`.
The initial `search_posts_all` query returned status 402 (`credits depleted`). After funding, rerunning
`from:XDevelopers -is:retweet` returned `isError=false` and eight public posts. Returned post IDs, X URLs,
author IDs, and timestamps were validated. A subsequent authenticated local-app UI test installed the provider,
discovered all 76 tools without assigning any to MainAgent, and explicitly assigned 16 public-read tools.
Repeating discovery through the UI preserved exactly those 16 assignments and their approval requirements.
GPT-5.4 then requested `search_posts_all` through agent chat; after UI approval it returned eight posts and
summarized the latest three with dates and direct X links. The tool input contained only `query`, `max_results`,
`sort_order`, and `post.fields`, with no empty optional arguments. These fixes have not been deployed.
This catalog addition creates no tenant server, credentials, or tool assignments
until an administrator installs it. Removing the entry reverses the catalog change; tenant installations are
managed separately through the existing MCP settings.

## Discovery and model arguments

Successful discovery and credential reconnects import new tools into the tenant catalog, but never assign
those tools to MainAgent or any other agent. Administrators choose the tools each agent can use. Existing
assignments are preserved; this change does not revoke tools assigned by previous discovery runs.

Auto-import locks the server and reads its latest stored catalog, then inserts all new definitions in one
transaction. Concurrent imports recheck saved rows; disabled and archived imports keep the administrator's
choices. Unrelated name collisions fail the entire import instead of silently skipping part of the catalog.

The Responses API adapter explicitly sends `strict: false` for function tools unless the caller opts into
strict mode. This preserves optional fields in remote MCP schemas. Omitted date, ID, and pagination arguments
stay omitted rather than being forced into empty placeholders. MCP still validates supplied arguments against
the remote JSON Schema before execution; invalid strings and disallowed nulls are not repaired or dropped.

Regression coverage protects catalog-only imports (no agent assignments), preservation of existing imports,
and Responses conversion with omitted, false, and true strict settings while retaining optional parameters.

Network discovery is fenced against a fingerprint of the server's connection configuration captured before the
remote request. Endpoint, auth, disable, and OAuth client-secret changes cause persistence to reject the stale
result, so the caller must retry against the current configuration. Concurrent catalog refreshes retain valid
results when the connection configuration is unchanged.

## Resources

Agents read MCP resources with two tools. `list_mcp_resources(server, kind, cursor)` lists either the
resources or the URI templates (`kind="templates"`) a server publishes. `read_mcp_resource(server, uri)` reads one
URI. A server counts as connected for a run only when at least one enabled tool imported from it is in that run's
tool catalog. That catalog already applies agent assignment, scoped-runtime `mcp_server` enablement, and per-user
OAuth visibility. The resource request then goes through that tool's server record and credential path: OAuth
refresh, interactive-only enforcement, grant access checks, and marking the credential `needs_reauth` on a 401.
A server that has no tools assigned to the agent is unreachable. Assigning any MCP-server tool to an agent, through
the single-tool enable endpoint or a tool snapshot, converges both resource tools onto it (the Tools UI labels them
"required for MCP servers").

The URI must be sent exactly as the server listed it, or exactly as expanded from a listed template. The MCP SDK
serializes URIs canonically, so a non-canonical URI (for example an uppercase scheme) is rejected before any request
is sent. Servers that do not advertise the `resources` capability return `resources_supported: false` from
`list_mcp_resources` without sending a list request. Listings keep only `uri`/`uriTemplate`, `name`, `title`,
`description`, `mimeType`, and `size`; icons (often inline `data:` images), annotations, and `_meta` are client UI
hints. Read contents keep `uri`, `mimeType`, and `text`; binary (`blob`) contents are described by MIME type and size
instead of being returned as base64. `list_mcp_resources` takes an optional `query` that keeps only entries whose
URI, name, title, or description contains it (case-insensitive). The filter applies to the returned page, and the
response reports `page_item_count`. The hosted Svelte server, for example, publishes 204 resources in one page
(about 46 KB), and `query="routing"` narrows that to the routing docs. Neither tool caches, chunks, or caps its
output: size is handled by the framework's generic tool-result budget (see `AGENTS.md`, "Tool result size"), so a
listing or document larger than the model's budget arrives as a truncation envelope whose paths page back through
`get_cached_result`.

Of the catalog servers, Notion documents static reference resources (for example `notion://docs/memory`).
Metabase and PostHog also document resources. Linear, Datadog, Atlassian, Amplitude, Asana, and HubSpot document
tools only. An authenticated `initialize` call is the authoritative check: it reports whether a server advertises
the `resources` capability.

## Runtime sessions

Each API worker can keep up to 128 initialized MCP transports. Tool calls and resource reads in the same tenant,
user, conversation, agent and server scope share a session for up to 60 seconds after the last call. The worker
checks server access and resolves current credentials before every operation. A changed endpoint or credential
opens a fresh session. Failed requests surface to the caller without automatic replay. Catalog discovery and
calls without an identified conversation use a single-operation session.
