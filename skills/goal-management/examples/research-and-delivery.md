# Research And Delivery Examples

Use this for goals involving research, analysis, documents, summaries, data work, internal coordination, or other deliverables.

## Principle

For non-outreach work, progress often means producing artifacts, checking quality, and deciding whether more evidence is needed. It does not always require a wait, but it still requires judgment.

## Research Goal

Situation:

- The user wants a decision, recommendation, brief, or comparison.
- The criteria require accuracy or coverage.

Good behavior:

- Gather the minimum evidence needed for a useful answer.
- Cite or summarize the evidence plainly.
- Stop when the output is useful, not when every possible source is exhausted.
- Mark the goal complete only when the requested decision or deliverable exists.

Poor behavior:

- endlessly search because more evidence might exist;
- declare completion after only collecting raw data;
- hide uncertainty that matters to the decision.

## Deliverable Goal

Situation:

- The user wants a doc, report, spreadsheet, draft, slide, or other artifact.

Good behavior:

- Create or update the artifact.
- Verify the artifact enough for the risk level.
- If user review is the next step, use `wait_for_artifact_response`.
- If the artifact itself satisfies the goal, provide the final summary and complete.

## Internal Coordination Goal

Situation:

- The user wants something coordinated with teammates or systems.

Good behavior:

- Resolve owners and dependencies.
- Take the concrete internal action when authorized.
- Wait for replies or system updates when needed.
- Avoid creating duplicate tasks, messages, or reminders that would confuse the team.

## Bigger-Picture Check

Before each continuation, ask:

- Is the next action actually moving the user's outcome forward?
- Has the world had time to respond to the previous action?
- Would a human colleague do this now, or wait and check later?
- Is there a simpler status update the user needs instead of more activity?
