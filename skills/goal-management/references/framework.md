# Goal Framework Reference

Use this when you need to decide how to represent progress in goal mode.

## Durable State

- `in_progress`: agent-owned work can still continue now.
- `waiting`: the goal is paused on user attention, artifact review, a continuation, or another explicit wait.
- `blocked`: progress cannot continue without intervention or the system could not safely automate the next step.
- `paused`: the user paused the goal.
- `completed`: all criteria are satisfied with evidence.
- `cancelled`: the goal is intentionally stopped.

The framework projects goal state after each run. Your job is to do real work and describe it truthfully; do not pretend a wait or completion happened without the corresponding tool/event evidence.

## User-Owned Attention

Use user attention when the next decision belongs to the user:

- The user must review or send a draft: create it with `create_artifact_for_review`, wait on the returned id with `wait_for_artifact_response`, and present that same id.
- The user must choose between options or provide missing details: use `ask_question`.
- The user must approve a sensitive action: use the available approval flow.

Do not leave a goal `in_progress` with prose like "let me know what you think" when a structured attention tool exists.

## External Waits

Use external waits when progress depends on something outside the current turn:

- someone replies, accepts, declines, signs, pays, approves, or uploads;
- a meeting happens;
- a webhook or workflow event arrives;
- a scheduled check should run later.

Use `delay`, `wait_until`, or `wait_for_any` for durable external waits, including workflow-backed time, catalogued event, and race waits. The wait purpose should say what to re-check before deciding the next action. For record/status/field changes, query `search_workflow_events(surface="goal_wait")` for the owned `event_id` and filter fields instead of inventing property-change waits or guessed filters.

## Action Evidence

Treat artifact action events as factual progress:

- sent email or message;
- scheduled meeting;
- submitted form;
- created task;
- launched workflow;
- completed artifact review.

After such an event, choose the next step from the updated state. If the natural next step is waiting for a response or external update, wait instead of producing another immediate touch.

## Completion

Complete only when:

- every required criterion is satisfied, skipped with explicit rationale, or failed with explicit rationale;
- the current status is no longer waiting on a person, artifact, system, or future time;
- the response includes a succinct final summary and any important evidence.

Do not complete because "the best immediate action is done" if the actual criterion requires acceptance, reply, payment, signature, or another future result.
