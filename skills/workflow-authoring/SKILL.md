---
description: Use for creating, inspecting, changing, or troubleshooting workflow-owned automations and their triggers.
agents:
  - MainAgent
tags:
  - workflows
  - automations
  - authoring
required_tools:
  - create_automation
  - delete_automation
  - get_automation
  - launch_automation
  - list_automation_events
  - list_automations
  - pause_automation
  - resume_automation
  - run_automation_now
  - update_automation
---

# Workflow Authoring

Build workflow-owned automations from exact, reviewable contracts. Never guess or repair trigger identifiers,
event configuration, timezones, object types, graph schemas, or resource identifiers.

## Read Only The Relevant Reference

- Recurring trigger: read `references/recurring-triggers.md`.
- Event trigger: read `references/event-triggers.md`.
- Workflow architecture or raw graph: read `references/workflow-model.md`.
- Agentic playbook configuration or change: read `references/agent-playbooks.md`.

Read each required reference once per task. The references, not this file, own the detailed field contracts.

## Choose The Right Runtime

Use an automation for a durable process that runs on a schedule or catalogued business event. An active goal's delay,
reply wait, approval wait, or external-condition wait belongs to `delay`, `wait_until`, `wait_for_any`, or
`wait_for_artifact_response`; do not replace it with an automation.

The high-level automation tools currently accept exactly one `RECURRING` or `EVENT` trigger. Do not send `ONE_TIME`,
`run_at`, or `expires_at`; the API rejects them. Do not approximate unsupported one-time, filtered-cron, manual,
direct-entry, multi-trigger, or exit-trigger behavior with a broader event or recurring schedule.

Use an `AGENTIC_PLAYBOOK` for normal instruction-driven work. Use raw nodes and edges only when a trusted current API
contract supplies the workflow type and every node and edge field; otherwise use the workflow builder.

## Authoring Procedure

1. Establish the requested contract: name, standalone instructions, trigger, object type, event restrictions, output
   target, tools/resources, approval policy, and whether the user wants activation after review. Ask only for missing
   facts that change execution, such as a timezone, Slack channel ID, field identifier, or ambiguous event.
2. Load the reference for the selected trigger and follow its exact catalog, configuration, and verification rules.
3. For an agentic playbook, load `references/agent-playbooks.md` and select only the capabilities the instructions
   require.
4. Call `create_automation`; it always creates a draft. Keep the returned `artifact_ids` entry for presentation. Use
   `instructions` for an agentic playbook or exact `nodes` and `edges` for a deterministic graph, never both.
5. Call `get_automation` with the returned `journeyUuid`. Verify the name, object type, workflow type, draft status,
   Agent Request or graph, and the single `agent-automation-trigger` against the requested contract.
6. If readback differs, keep the automation unlaunched and report the mismatch. Otherwise include
   `<artifact ref="RETURNED_ID" />` so the user can review the draft, then summarize when it runs, what it listens to,
   what it can do, where output goes, and that it remains a draft.
7. Launch only after the user confirms the persisted specification.

## Existing Automations

Use a known, previously verified journey UUID directly. Call `list_automations` only when the UUID must be resolved,
then call `get_automation` before any mutation because the list result omits complete trigger and graph detail.

Trigger updates replace the complete trigger; resend every required trigger field. Load the relevant trigger reference,
apply the update, and read back the automation before reporting success.

Follow `references/agent-playbooks.md` for Agent Request or graph changes. Never delete and recreate a workflow without
explicit approval.

## Lifecycle Safety

- Launch or resume only after readback and explicit confirmation.
- Pause only when the user requests or confirms it. If correctness is uncertain, report the concern and offer to pause.
- Confirm before run-now because the workflow may call tools with external effects.
- Confirm the exact name and UUID immediately before deletion.
- Read back after every lifecycle mutation except deletion and report persisted state.

Do not say a workflow is ready until its exact trigger and runtime contract have been read back and the user has
reviewed them.
