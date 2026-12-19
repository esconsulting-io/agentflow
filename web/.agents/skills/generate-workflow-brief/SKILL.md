---
name: generate-workflow-brief
description: Generate or update the Markdown working brief for one discrete workflow in the AgentFlow standalone app from its reviewed Behavior ID.
---

# Generate a Workflow Brief

Create or maintain one focused Markdown brief for one discrete workflow in this project. Use this skill when the user selects a Behavior ID for the next preview or implementation, or asks to generate/update that workflow's brief.

## Project sources and boundaries

- Read `PROJECT_PLAN.md` and `docs/behaviors.json` first. The JSON is the sole working source for parent groups, Behavior IDs, triggers, expected results, conditions, combination proposals, E2E IDs, and per-row statuses. Project-level findings, source evidence, decisions, rationale, and policy belong in `PROJECT_PLAN.md`; do not add them to the JSON. The brief adds workflow-specific working detail and must not become a competing status ledger. A Google Sheet is only a viewing aid and is never used to manage state.
- Resolve one Behavior ID. If the user gives only a parent goal with multiple candidate rows, list the rows and ask which one to brief. If the project sequence names the next row, use that row and state the choice.
- Use the source map and evidence notes in `PROJECT_PLAN.md`, then inspect only the relevant source screen/components and SDK contracts. Separate source-observed behavior from the proposed standalone behavior and unresolved contracts; record findings and decisions in the plan.
- Keep each brief to one trigger and one independently observable expected result. If the selected row combines outcomes that can pass or fail independently, flag the split for inventory review instead of silently merging them.
- The project is a new standalone Vue app using Auth0, tenant/product/scope hierarchy context, Acorn Vue components, and the AgentFlow Core SDK. Keep the brief within that scope and do not add unrelated product or source-app branding.
- Treat all inventory entries as candidates until their definition is reviewed. Never infer preview approval, implementation completion, E2E success, or manual QA from prose alone. Do not import QA outcomes or notes from outside this project's own evidence.

## Output

Write the brief to `docs/workflows/<behavior-id>.md`, using the Behavior ID verbatim in the filename. Create the directory if needed. Preserve the stable Behavior ID and E2E test ID from JSON. Link back to `PROJECT_PLAN.md` and the canonical inventory row.

Include only sections useful for this workflow, drawing from this structure:

1. **Status and identity** — Behavior ID, parent goal, product area, linked E2E test ID, and current statuses copied from JSON with a note that JSON is canonical.
2. **Behavior definition** — user trigger, expected result, conditions, permissions, role, tenant and hierarchy context, and required starting data. Mark unresolved items explicitly.
3. **Source evidence and scope** — link to the relevant evidence/findings section in `PROJECT_PLAN.md`; distinguish observed source behavior from the standalone behavior being defined.
4. **User path and acceptance checks** — concise steps with visible outcome at each meaningful checkpoint; include persistence/read-back after reload for mutations, and applicable loading, empty, validation, denied, failure, retry, cancellation, or recovery states.
5. **Combination coverage** — record the dimensions, allowed/rejected/dependent/boundary cases, and coverage rationale from the inventory. Exhaust finite, tractable combinations; state any omitted cases and residual risk.
6. **Low-fi preview and approval** — intended screens/states and relevant Acorn components; leave approval pending until the user explicitly approves a concrete preview revision.
7. **Implementation Goal** — focused scope for connecting the approved UI to Auth0 identity, selected hierarchy context, and Core SDK operations; record the Goal link/status only when it exists.
8. **Unit and E2E verification** — apply `.agents/skills/agentflow-unit-testing/SKILL.md` for app-owned logic. Preserve exactly one mapped browser E2E definition for this Behavior ID, with any required data-driven cases, real Auth0 identity/Core SDK integration, authoritative persistence checks, and isolated test data/cleanup.
9. **Open decisions and evidence** — link to the relevant plan section for project findings, decisions, and evidence; keep the brief focused on this workflow's implementation and review needs.

Do not fill sections with generic boilerplate. For a candidate row that is incomplete, label the brief **Draft — needs workflow review**, show the concrete gaps, and keep preview, approval, Goal, E2E, and QA statuses unchanged. A brief does not approve its own workflow or authorize implementation.

## Keep project records aligned

When a workflow definition, mapping, or per-row status changes, update the JSON and brief as applicable. Put new findings, source evidence, decisions, rationale, blockers, or deferrals in `PROJECT_PLAN.md`, and link to that section from the brief if needed. Never duplicate project decision records in the JSON or leave a completed step only in chat.
