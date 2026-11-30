---
description: Create and maintain a user-visible multi-step plan with planning and update_artifact. Use for work that benefits from tracking ordered steps and their progress.
agents: []
tags:
  - planning
required_tools:
  - planning
  - read_artifact
  - update_artifact
required_artifacts:
  - draft_plan
---

# Planning

Use a plan when a task has several meaningful steps or dependencies. Keep simple
questions and one-step actions direct. A plan tracks the work; it does not start
a goal, schedule an automation, or authorize external actions.

Call `planning` with a short title and ordered, actionable step descriptions.
The calling agent authors the steps directly; the tool persists a `draft_plan`
artifact. Present it using `<artifact ref="ID" />` with the ID returned in
`artifact_ids`. Do not invent an artifact ID or start a second plan to update one.

Read the plan with `read_artifact`, then use `update_artifact` with its content hash and a focused JSON patch to record
progress. Mark the current step in progress before doing it, complete it only
when its outcome is verified, and record blockers accurately. Revise remaining
steps when new information changes the work. Keep updates brief and useful.

Planning remains optional. Goal management has its own run-scoped playbook and
journal; an active goal alone does not require a plan artifact.
