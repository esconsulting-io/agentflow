# Portable authored agents

Tenant admins export an authored agent with `GET /api/v1/agents/{agent_id}/export` and create a destination agent
with `POST /api/v1/agents/import`. Export is read-only and uses one consistent database snapshot. The versioned
`agentflow.agent.v1` document preserves authored settings, delegation locks, tool approval/timeout overrides, ordered
prompt selection, and the agent's direct resource and parent/child references. Runtime state, tenant identities,
execution history, source provenance, and credentials are not copied.

Import the individual resources separately using their existing export/create endpoints, or choose resources already
installed in the destination. Supply a new agent name, the exported `document`, and a `bindings` object with a
source-ID-to-destination-ID map for every reference kind:

The separate bindings file has this shape; fill each map from the exported reference lists:

```json
{
    "tool_ids": {},
    "required_tool_ids": {},
    "skill_ids": {},
    "artifact_type_ids": {},
    "knowledge_base_ids": {},
    "prompt_block_ids": {},
    "mention_type_ids": {},
    "parent_ids": {},
    "sub_agent_ids": {},
    "prompt_chip_agent_names": {}
}
```

Build the import body from the unchanged export and the reviewed bindings, for example:

```python
import json
from pathlib import Path

request = {
    "name": "DestinationAgent",
    "document": json.loads(Path("agent.json").read_text()),
    "bindings": json.loads(Path("bindings.json").read_text()),
}
Path("import.json").write_text(json.dumps(request))
```

Every map is required, including
empty maps. Each map must cover exactly its exported source references, even when the destination ID happens to be
identical. Distinct source references cannot collapse to one destination resource. Source IDs are never looked up in
the destination implicitly. The caller must review resource meaning and dependency compatibility; matching names alone
does not prove identical tool or resource behavior.

`prompt_chip_agent_names` covers the distinct target names in explicitly authored prompt chips. Those names are rebound
without changing chip labels or prompt text, and the destination targets must exist and be active. An explicit empty
chip list remains empty; `prompt_chips: null` retains package defaults rather than copying environment-specific defaults.

Every source reference appears in the document's `references` list as `{kind, id, name}`. This review metadata identifies
selected tools, dependency tools, skills, artifact types, knowledge bases, prompt blocks, mention types, parents, children,
and targeted prompt-chip agents without needing access to the source database. Import requires complete, unique metadata
coverage. These names never select destination resources; explicit binding maps remain authoritative.

`required_tool_ids` are dependency capabilities owned by resource convergence, rather than direct selections.
Bind these IDs explicitly too; built-in tool row IDs
can differ across tenants. Import derives these capabilities through the destination's normal resource rules and
requires its final complete tool set to match the selected and required bindings exactly. It cannot grant an arbitrary
hidden capability or silently introduce an undeclared one. Managed dependency bookkeeping is recomputed.

`prior_disabled_tool_ids` preserves required tools the source user had explicitly disabled before a resource required
them. Import binds these through `required_tool_ids`, seeds inactive user decisions in the creation transaction, and
lets normal requirements convergence activate them. Removing the requirement later restores the user's disabled choice.
Raw internal management flags are never copied. Other active source selections, including non-derived source defaults,
become explicit destination user selections; the source installation's future default-seeding policy is not carried over.

The existing creation writer validates model policy, delegation locks, resource availability, knowledge-base access,
prompt ownership, tool requirements, and parent/child graph constraints. Settings, assignments, prompt snapshots,
relationships, and the creation audit commit together. Invalid destination resources or incompatible dependencies
leave no imported agent. Imports create a fresh agent; they do not mutate the source or overwrite an existing agent.
Export verifies selected catalog owner scope and KB read authority before returning reference names; inaccessible
resources refuse the whole export. Both normal creation and import use the verified selected scope for resource grants.

Code-defined agents require installation from their owning package and return `409 agent_export_unsupported`.
Configured guardrail instances also return that conflict because replacing instance settings with catalog defaults
would change behavior. Unknown metadata also conflicts rather
than silently changing policy. Unsupported assignment configuration and settings classified as sensitive by the shared
redaction helpers fail export explicitly; successful exports never substitute redacted text. Import rejects sensitive
settings as `422 agent_import_invalid`. Opaque secrets cannot be inferred from arbitrary prose, so authored prompts
and context should never contain credentials. Missing or inaccessible source agents retain normal `404`/`403` behavior.

The PostgreSQL regression flow in `tests/integration/test_agent_portability.py` protects exact settings and overrides,
two-tenant resource rebinding, source isolation, missing binding rejection, changed dependency rejection, late prompt
rollback, relationship cycles, sensitive-value refusal, and explicit conflicts for code agents and guardrail instances.
The export query count remains fixed as assigned resources and relationships increase. No schema migration is needed.

`keep_messages` retains the existing compaction policy: a nonnegative count of recent user messages kept verbatim,
including `0` for no retained tail. Creation, normal detail, portable definitions, and evaluation fingerprints retain
this value. As with availability, ordinary settings-history restoration preserves the current policy; it does not
rewrite old history documents to invent an earlier value.
