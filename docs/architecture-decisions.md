# AgentFlow architecture decisions

Accepted November 28, 2026. Each decision records its scope and the evidence needed to change it.

| Area | Decision and rationale | Operational consequence |
| --- | --- | --- |
| Tenant-admin access | A signed tenant administrator may search the tenant's private attachments and import another member's turn into Agent Lab. This supports tenant-wide administration. | Enforce the tenant boundary and ordinary user ownership at the read boundary. Record source identifiers and content fingerprints for a Lab import. Keep transcript text out of the audit entry. |
| Explicit model choice | Honor the selected model whenever it is available to the principal. If it is unavailable and policy permits another model, record the requested model, replacement and reason. | A live or reloaded conversation must show the substitution. Availability and budget authorization remain independent decisions. |
| Memory and wiki | Personal memory holds durable facts and preferences about a user. Wiki pages hold maintained, structured knowledge within the page's assigned scope. Both can draw on the same conversation. | Share transcript loading only when owner, partition and cursor match. Each curator retains its own permission checks, write destination and progress. |
| Provider transports | Core owns the chat request, result, usage and rejection contracts. Native transports handle Anthropic Messages, Bedrock Converse, and OpenRouter chat. LiteLLM handles other chat providers. | Qualify streaming, finish reasons, reasoning, tool calls, cache affinity and charge evidence at the wire. Embedding, batch, decision and Responses operations each require their own qualification. See [provider adapters](provider-adapters.md). |
| Unknown provider outcomes | After 24 hours, settle an unresolved hold with a marked estimate. Use the reserved ceiling when partial evidence cannot establish total usage. | Retain the original estimate and append a linked adjustment when authoritative cost arrives. See [funder recovery](operations/funder-recovery.md). |
| Tenant connections | Enable the bounded engine registry with a pool size of one per tenant. A shared connection proxy with SQLAlchemy NullPool is the intended deployment architecture. | Overflow can exceed one connection per tenant. Retire the registry only after proxy capacity, tenant routing and transactional connection behavior are verified in each installation. |
| Custom-tool authentication | The host attaches integration credentials to approved requests. Transition saved tools and verify their source versions before disabling the legacy raw-access path. | An inventory of ECS services or RDS instances identifies deployments. Retirement also requires evidence from saved tools and any consumers of the old interface. |
| Agent execution | Keep the existing agent loop as execution owner. The provider seam and durable job state have distinct responsibilities that can be tested without another runner. | Revisit when a second execution mode needs the same orchestration or when an extraction demonstrably removes duplicated behavior. See [background execution](async-execution.md). |

Tenant-administrator authorization is shared by API/Lab guards and framework attachment tools through
`agentflow_core.identity.authorization`: signed exact/wildcard `agentflow:admin` permission, plus the existing explicitly
enabled local-development human bypass. An ambient admin flag or role label grants no attachment authority.
Framework attachment reads and searches also require the signed principal tenant to match the bound execution
tenant. Ordinary users retain conversation/uploader access checks; the accepted administrator policy still permits
reading other members' private attachments within that tenant.
