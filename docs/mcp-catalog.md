# MCP Catalog Curation

AgentFlow's MCP quick-install catalog is intentionally narrower than the public MCP ecosystem.
An entry is installable only when it fits the current backend contract:

- public HTTPS Streamable HTTP endpoint with a concrete path
- no local stdio, npm, uvx, desktop, or third-party proxy requirement
- auth is one of AgentFlow's supported MCP auth types: `none`, `static_headers`, or backend-owned OAuth
- endpoint validation remains strict; catalog entries must not add credentials in query strings or private URLs

`blocked` means the provider may become compatible after a targeted backend/catalog contract addition.
`unsupported` means the provider's current MCP offering is outside the runtime contract.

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
