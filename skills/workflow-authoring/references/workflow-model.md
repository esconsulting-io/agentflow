# Workflow Model

## Ownership And Entities

The API persists a workflow as a journey and owns validation, publication, and execution. AgentFlow owns the
model-facing automation tools and review artifact. The SPA owns visual authoring. Never synthesize data at one layer to
hide an invalid or incomplete owner contract.

- **Journey/workflow:** durable definition with name, object type, workflow type, metadata, status, and versions.
- **Entry trigger:** rule that creates instances from events, schedules, filtered scans, or manual entry.
- **Node:** executable step with a stable key, node type, display metadata, and type-specific config.
- **Edge:** directed transition between node keys, optionally with a branch condition.
- **Instance:** one execution for one entry object or scheduled run.
- **Version:** immutable published snapshot used by executions.
- **Automation artifact:** AgentFlow review surface linked to the journey; it is not the persisted contract owner.

## Workflow Types

`AGENTIC_PLAYBOOK` is the normal AgentFlow automation type. `create_automation` turns its instructions and runtime
options into one Agent Request node. A future execution starts in a new context, so its instructions must stand alone.

`DETERMINISTIC` describes a deterministic graph. Raw graph input can use either workflow type when a trusted current
contract defines it; recurrence alone does not determine the workflow type.

The high-level tool does not expose the API node catalog. Do not construct raw nodes from UI labels, component names,
or memory. Use the workflow builder unless a trusted current contract supplies the entire graph schema.

## Engine Versus Automation Facade

The workflow engine supports `EVENT`, `SCHEDULE`, `FILTERED_CRON`, `MANUAL`, and triggerless direct entry. A journey may
own multiple entry triggers. AgentFlow's high-level automation facade owns one event or schedule trigger with the fixed
key `agent-automation-trigger`.

The trigger object type must agree with the journey object type. A concrete event type can be inferred by the API;
`syncly.field_changed` returns wildcard compatibility and therefore needs an explicit outer object type.

## Raw Graph Contract

```json
{
  "nodes": [
    {
      "key": "stable-node-key",
      "nodeType": "exact-api-node-type",
      "name": "Display name",
      "config": {}
    }
  ],
  "edges": [
    {
      "fromKey": "stable-node-key",
      "toKey": "next-node-key",
      "condition": null
    }
  ]
}
```

- Node keys are nonempty and unique.
- Every edge endpoint names an existing node key.
- Node config and branch conditions follow the selected node type's API schema.
- Do not send both raw nodes and Agent Request fields, or an empty raw node list.

The SPA can lose Agent Request fields or canonical edge topology when legacy builder metadata disagrees with the
persisted graph. Do not route an advanced graph through the SPA for editing unless that round trip has been verified.

## Lifecycle

Creation persists a draft journey and entry trigger. Launch publishes an immutable version and activates execution.
Pause stops new execution; resume reactivates it after review. Run-now is available only for recurring schedule
triggers.

Journey status and trigger activity are separate persisted facts. Read both after a write. Mutation responses and
`list_automations` are compact projections; `get_automation` is the detailed read path for nodes, edges, and triggers.
