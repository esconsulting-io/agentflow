# Domain Concepts

| Primitive | What it owns |
| --- | --- |
| Agent | A model-backed conversation loop with its own assigned tools, prompts and resources. |
| Sub-agent | An agent invoked by a configured parent through the tool interface. |
| Tool | A callable operation with an input schema and an execution contract. |
| Integration | A connection to an external service. A tool can use an integration to perform an operation. |
| Toolkit | A group of tenant-configured tools distributed together. |
| Prompt block | A named section of the instructions or context assembled for a model call. |
| Skill | Instructions an agent can load on demand from its assigned catalog. |
| Artifact | A typed result the conversation can store and render. |
| Knowledge base | A searchable collection of published documents. |
| Extension | An installed package that contributes code and content to a deployment. |
| Content root | The directory where the framework discovers an installation's or extension's named content. |
| Bundled content pack | A content directory distributed with Core and discovered at startup. |

The extension walkthrough shows how these contributions are registered. [Extending AgentFlow](guides/extending-agentflow.mdx)

## Knowledge base

An active, published searchable index. Its source may be a website, file, or another supported input, but source type does not change retrieval semantics. Initial ingestion creates a provisional resource that is not a knowledge base for catalog or search purposes until it is published.

## Knowledge base source

The provenance and ingestion configuration used to build or refresh a knowledge base. Source lifecycle state belongs to creation and refresh operations; it does not make an already-published index unsearchable. A failed refresh preserves and continues serving the last published index.

## Knowledge base availability

Administrator policy that determines whether a knowledge base may appear in agent catalogs or be used during agent execution. Tenant policy is the baseline; an effective scoped decision may further narrow or restore availability for a canonical scope path. Availability does not create, remove, or rewrite an agent registration.

## Scope path

The ordered provider-resolved ancestry used for scoped policy evaluation. A runtime scope path is canonical and authenticated; clients may not substitute a different path. Providers define their own hierarchy, such as product -> HQ -> account, before passing normalized scope references to AgentFlow core.

## Effective resource decision

The winning add, remove, or override for one resource after applying the tenant baseline and each scope-path level in order. The decision retains its source, action, enabled state, and public binding metadata even when the winner removes the resource.

## Runtime policy snapshot

The immutable server-owned record of effective scoped configuration and resource decisions for one authenticated principal and canonical partition. Runtime session tokens carry snapshot identity and integrity claims, while middleware reloads the snapshot and treats it as the maximum authority for catalogs, direct execution, and data access.

## Agent knowledge base registration

The persisted relationship expressing an agent's choice to use a knowledge base. A registration is effective only while the knowledge base is available. Temporarily making a knowledge base unavailable preserves registrations so the agents' prior choices resume if an administrator makes it available again.

## Prompt chip

A welcome action with an icon, a display label, and the user-message prompt submitted when selected. A chip can optionally name the chat agent that should receive its prompt. Prompt-chip order is meaningful.

## Default prompt chips

The code-owned ordered prompt-chip list that applies to an agent with no stored prompt-chip override.

## Agent prompt-chip override

A complete ordered prompt-chip list stored for one agent. An absent override inherits the defaults; a present empty list intentionally shows no prompt chips.

## Effective prompt chips

The list exposed to clients after resolving an agent's prompt-chip override against the defaults. Resolution checks whether the override is absent and never uses list truthiness.

## Agent prompt composition

The ordered prompt blocks saved for one agent. New agents start from one invocation-neutral composition: the shared default blocks, every global static block, and the registered blocks whose `agents=` targeting names the agent (such as its `*_role` block). Direct and delegated behavior is added at runtime rather than persisted as agent identity; `direct_only` blocks stay in the composition and are suppressed at delegated position.

## Data provenance block

The platform-owned `data_provenance` block that tells an agent how to treat files, knowledge-base passages, connected records, wiki pages, memory, and retrieved conversations as evidence rather than user intent.

## New agent defaults

The ordered tools, skills, artifacts, prompt blocks, and guardrails preselected for a user-created agent. These are creation-time recommendations for a flexible agent, not assignments inherited from `MainAgent` and not a statement about whether the agent will be invoked directly or by another agent.

## Reviewed catalog draft

A persisted tool or skill definition awaiting explicit catalog creation. `/tools/from-draft` and
`/skills/from-draft` save the catalog entry, agent assignments, draft creation receipt, and review-marker
resolution in one transaction. Retrying returns the existing catalog identifier; a saved draft can also repair
an omitted assignment. Creation receipts are server-owned state and cannot be forged through artifact PATCH.
Tool finalization additionally requires the permission fingerprint returned by validation for the reviewed definition.

Catalog audit events for tool, skill, and artifact-type writes join the mutation transaction. They record the actor,
resource, operation, selected agent identifiers, and definition hashes. Source, skill bodies, MDX, and example data
stay out of audit rows. Artifact-type review-marker updates commit with the catalog and audit before notifying viewers.

## Agent Lab candidate

A selectable agent or sub-agent configuration in an Agent Lab experiment. Candidate identity is the persisted slot ID (`candidate_id`); repeated selections of the same agent are distinct candidates.

Tenant administrators may seed a Lab session from any conversation in their tenant, including another user's
private conversation. The server audits the source owner, source part identifiers and content hashes without
putting private text into the audit event. Lab seed copies remain part of the Lab session until that session is
deleted; source deletion does not erase the separate Lab copy. Session owners can delete a Lab session and its
child lanes even when changes to its original agent make the experiment read-only.

## Agent Lab lane

The execution record for one candidate in one Agent Lab prompt. A lane owns the child conversation and observed/run state; it is not another agent.

## Execution protocol block

The platform-owned `execution_protocol` block containing universal task-completion and validation rules. It is distinct from user-authored guidance.

## Instructions block

Optional user-authored guidance stored as the `instructions` block in an agent's namespace. It is not seeded for new agents and remains in the library, unselected, when the composition is reset.

## MCP server configuration

Tenant-owned configuration that makes an MCP server available and declares its authentication method. An OAuth MCP server can be enabled without any administrator connecting an account. Static-header credentials belong to the tenant; no-auth servers have no credential.

## MCP user connection

One user's OAuth grant for one tenant-configured MCP server. Administrator privileges do not change its ownership: an administrator who connects is still an individual user, and the grant is never shared with the tenant.

## MCP tool catalog

Tenant-local, access-neutral metadata describing tools exposed by an approved MCP server. Catalog presence and agent assignment do not grant access to an OAuth MCP tool.

## MCP user tool projection

The exact MCP tools observed through one user's current OAuth grant. For OAuth MCP servers, this projection determines which catalog tools may enter that user's conversation and execute. Static-header and no-auth MCP tools remain tenant-visible, and non-MCP tools are unaffected by this projection.
## AgentFlow installation

One independently operated AgentFlow deployment, identified by an immutable
`AGENTFLOW_INSTALLATION_ID`. Replicas share that identity; an environment clone does not.

## Installation-control database

The installation-global PostgreSQL authority for the provider catalog and AgentFlow execution
spend. It is separate from database-per-tenant application state and must be backed up,
restored, and cloned together with the installation identity it owns.

## Budget funder

The single budget subject whose balance admits and is charged for one paid provider attempt. A funder is resolved
before provider I/O and is distinct from both the authenticated actor and the business attribution subject. A
child account can use its parent's pool; it uses its own fund only when independent mode is explicitly set for that
account.

## User budget limit

An additional monthly admission limit for the initiating human. Both the funder's available budget and the user's
limit must admit the request. A user limit does not create another funder or duplicate a provider charge; historical
user spend and outstanding attempts count toward it even when the user's calls have different attribution scopes.

## Budget actor

The authenticated human, machine, service, or administrator that initiated an operation. Actor identity comes from
the verified principal and cannot be replaced by a scope or budget extension.

## Budget attribution subject

The business scope to which usage is reported. Attribution does not decide which balance is enforced: a child
account remains the attribution subject when its parent's pool is the funder.

## Budget context

The immutable snapshot that carries exactly one funder plus separate actor and attribution subjects through queued,
child-agent, and provider-attempt work. Core treats provider-owned scope identifiers as opaque and enforces only the
generic separation and identity invariants.
