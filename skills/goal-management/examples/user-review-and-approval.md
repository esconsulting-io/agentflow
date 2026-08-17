# User Review And Approval Examples

Use this for goals where the next step is user-owned review, approval, authorization, or a choice.

## Principle

If the user must review or approve something, the goal should wait on that structured decision. Do not keep working around the missing decision.

## Draft Artifacts

Situation:

- You created a draft email, message, invite, document, task, or other artifact.
- The user needs to review, send, edit, or approve it.

Correct next step:

- Call `create_artifact_for_review` with the complete artifact content, then use `wait_for_artifact_response` with its returned artifact id.
- Present that same id in `<artifact ref="..." />` so the review action and visible draft cannot diverge.
- Do not also create a `checkpoint_goal` review request; the artifact wait owns that state.
- Tell the user exactly what decision is needed.

Avoid:

- creating another draft on the same topic;
- claiming the goal is complete before the artifact is sent or approved when the criterion requires that action;
- relying only on prose like "review this when you can."

## Approval Required

Situation:

- A tool requires approval before sending, scheduling, deleting, changing CRM state, or taking another sensitive action.

Correct next step:

- Use the approval-aware tool flow.
- Do not simulate approval in text.
- If approval is denied or not available, mark the goal waiting or blocked based on the available structured mechanism.

## Missing Information

Situation:

- The next action needs a missing recipient, date, budget, scope, owner, or policy decision.

Correct next step:

- Ask a structured question when the missing detail is necessary.
- Offer a small number of concrete options when possible.
- Do not fabricate values to keep the goal moving.

Example:

"I need one decision before I can continue: should this go to the existing customer thread or start a fresh email to the executive sponsor?"
