# Agentic Playbooks

## Instructions

A future workflow run does not inherit unstated creation-chat context. Instructions must specify:

- objective and trigger input
- data and tools to use
- decisions or calculations
- output and destination
- empty-data and failure behavior
- actions requiring user review

Do not embed secrets, temporary URLs, or unresolved mutable identifiers.

## Runtime Capabilities

`selected_tools` has three distinct states:

- omitted/null: full callable catalog visible to the automation agent
- `[]`: no callable tools
- nonempty list: exact requested subset

Use the smallest exact set that completes unattended work. Select tools from the current catalog, not by remembered
names. Context-limited tools may still be unavailable during a future execution.

Resource lists (`knowledge_bases`, `skills`, and `artifacts`) contain exact current identifiers. Do not invent them.

## Approval Policy

`tool_approval_policies` accepts `"always"`, `"never"`, or an object with `always.tool_names` and
`never.tool_names`. Named tools must be selected and cannot appear in both buckets.

Do not use global `"never"` for workflows that send messages, create meetings, mutate records, delete data, spend
money, or affect external people unless the user explicitly authorizes unattended action. Prefer read/analysis output
for review when authorization is ambiguous.

This policy governs future workflow tool calls. It does not authorize create, launch, resume, run-now, or deletion.

## Model And Execution Controls

Omitted values inherit runtime defaults. Set `model`, `temperature`, `max_tokens`, `max_turns`, `reasoning_effort`,
`enable_reflection`, or `verbose` only when the user asks or the task has a concrete constraint. Do not copy controls
from an unrelated automation.

## Output Target

- `target="current_conversation"`: append future results to the current conversation.
- `target="none"`: keep the workflow standalone.

The target is routing metadata, not part of the agent instructions.

## Update Boundary

The current `update_automation` contract does not support Agent Request, graph, output-target, or object-type updates.
Use the workflow builder or propose a replacement; never delete and recreate automatically.

The SPA does not reliably round-trip every Agent Request field created by AgentFlow. Before recommending visual edits,
warn that selected tools, approvals, model controls, resources, and instructions must be reverified after save.
