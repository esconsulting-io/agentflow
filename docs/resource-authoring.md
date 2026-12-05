# Resource authoring in chat

MainAgent delegates catalog creation and maintenance to `ResourceAuthorAgent` through one delegation schema and a short routing instruction. The author is an administrator-only
`SubAgent` with its own assignments; it does not inherit MainAgent's tools. Settings authoring selects the same agent.

The author uses one tool family for skills, tools, agents, guardrails, artifact types and prompt blocks:

| Tool | Behavior |
| --- | --- |
| `read_resource` | Lists a catalog or reads an exact resource; returns the existing create/update schemas. |
| `create_resource` | Creates through the owning API implementation after approval. |
| `update_resource` | Applies an approved partial update; requires the source revision when the API supports it. |
| `delete_resource` | Deletes/archives through the owning API implementation after approval. |

Existing `read_settings`/`edit_settings` are also assigned to the author for agent resource selections and prompt
composition. They retain their current names and contracts instead of adding duplicate assignment wrappers.

The API models, validation, ownership checks, transactions, audit behavior, and invalidation remain authoritative.
The framework tool facade uses an app-registered runtime, following the existing app-owned runtime registration
boundary. It never imports `app` into `framework` or calls the application over HTTP. Non-ASGI hosts must register
an implementation explicitly; absent registration fails rather than pretending a mutation succeeded.

This uses existing tool approval and operation receipts instead of introducing a second catalog draft/finalization
framework. The approver reviews exact arguments. A mutation result confirms persistence; approval alone does not.
Mutation tools are synchronous, forbidden in automated runs, and use `side_effects="once"` so the existing execution
receipt mechanism prevents blind replay of one logical tool call. A new user request is a new operation.

Skills keep supporting files inside their definition. `files` adds/replaces selected paths; `delete_files` removes
selected paths. Other paths remain unchanged. Workspace file tools do not edit installed skill content.

The existing specialized skills and draft editors remain available to the author for optional detailed review.
Publishing a conversation artifact and registering a reusable resource remain distinct operations. In ordinary chat,
resource mutations use approval; a draft by itself does not register anything. The existing artifact-lab Save endpoint
retains its Settings-origin contract and is not used as a generic normal-chat mutation endpoint.

Resource assignments are distinct from definitions. Creation supports the destination lists accepted by each existing
API. Agent definition updates do not rewrite assignment lists or guardrail instances. Code-managed and protected
resources retain the existing API restrictions. Guardrail policy updates retain the existing API's concurrency semantics;
revisioned skill/tool/agent/artifact/prompt updates require their exact source revision.

## Regression coverage

- `test_resource_authoring_crud.py` crosses real PostgreSQL/domain boundaries for all six resource types, partial
  skill-file edits, supported revision conflicts, deletion, and administrator enforcement.
- `test_resource_authoring_chat.py` scripts only the provider and human response. The normal chat endpoint,
  sub-agent dispatch, skill loading, approval persistence, tool execution, and resource persistence are real.
  It checks both approval outcomes and verifies authoring tools never enter MainAgent's provider requests.
- Sub-agents run their loop in one stable task even without progress messages. Per-event cancellation tasks must
  not substitute the parent's resource catalog for the child's after the first yield.

Migration `0453_resource_author` deactivates the former artifact-only system agent and MainAgent's system-default
specialized authoring grants. It preserves old conversations and explicit user assignments. Bootstrap seeds the new
author, its MainAgent relationship, and its own tool/skill/artifact assignments. The migration is a coordinated cutover;
rollback requires a forward repair rather than silently restoring obsolete authoring grants.
