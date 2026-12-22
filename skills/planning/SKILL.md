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

Create a visible plan when requested or when it helps the user track dependencies, decisions or blockers. A plan tracks the work; it does not start
a goal, schedule an automation, or authorize external actions.

Call `planning` with a short title and ordered, actionable step descriptions.
The calling agent authors the steps directly; the tool persists a `draft_plan`
artifact. Present it using `<artifact ref="ID" />` with the ID returned in
`artifact_ids`. Do not invent an artifact ID or start a second plan to update one.

Use the returned steps and content hash with `update_artifact` to patch progress. Read the plan only if needed. Update at meaningful milestones, scope changes or blockers. Mark a step complete only after verifying its outcome.

Planning remains optional. Goal management has its own run-scoped playbook and
journal; an active goal alone does not require a plan artifact.
