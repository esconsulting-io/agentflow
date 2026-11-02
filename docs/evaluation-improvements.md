# Improve an evaluation in Agent Lab

A completed candidate response can open **Improve in Lab** from the attempt's
Actions menu. The original response is preserved as an observed, read-only Lab
response. The existing Auto analyst may suggest up to two configurations. Review
and add them to the comparison; this does not create agents or execute proposals.

**Compare selected** evaluates the selected configurations on the original
question's complete turn sequence. Choose a winner, then **Evaluate on question
set** runs that configuration on all questions frozen into the source run.
**Promote to agent** becomes available after validation finishes and every answer
has a verdict. Creating the agent is a separate, explicit action. A failed verdict
is visible and does not automatically disqualify a configuration; the user decides
whether its results justify promotion.

## Preserved settings and limits

The comparison copies the source run's frozen turns, expected answers, required
and forbidden tool constraints, scenario identifiers, environment identifiers, and
saved tool responses.
It preserves the original judge model, reasoning and captured output limit.
Candidate provider settings come from the original request snapshot, with reviewed
proposal overrides applied. Each new run has its own explicit USD cap and keeps
normal tenant budget, model availability, resource eligibility and approval checks.

This is a configuration comparison against the current runtime and assigned
resource catalog. It does not replay historical code, historical prompt contents,
or a historical version of the environment's fixture implementation. Missing or
ambiguous original request snapshots are refused rather than guessed.

The original is never dispatched or overwritten. Comparisons and validations are
ordinary durable evaluation runs, linked to their Lab session and selected proposal
IDs. Same-model, same-reasoning configurations remain distinct candidate positions,
with proposal labels in Results. Reruns retain their original dispatch overrides.

Before promotion, the server verifies the current proposal matches the completed
validation, including its model, reasoning and runtime overrides. Validation must
cover the full source question set with the original judge settings. Promotion
uses the validated runtime settings rather than the source agent's current defaults.

## Regression coverage

- PostgreSQL persistence: two configurations with the same model and reasoning;
  frozen questions survive deletion or editing of their source set; judge caps and
  provenance survive storage and idempotent requests.
- Promotion: missing, running, partial, changed-setting or unjudged validations
  cannot promote. The actual promotion handler preserves the tested output cap,
  reasoning and explicitly empty resource selections.
- UI: the original remains unchanged while proposals are compared; one winner is
  sent to question-set validation; promotion needs verdicts and an explicit action.
  Reopening loads durable run references through the same session response builder
  used by mutations; the results panel reacts when detail replaces a list projection
  with the same session ID.
- Recommendation evidence selects the final successful provider request in a
  tool-using root response. Missing or ambiguous snapshots fail before recommendations.
  Background recommendations retain the verified funding context; unfunded jobs fail
  before provider dispatch.
- Negative controls: tests fail when output caps are dropped or promotion validation
  is bypassed, using process-local mutations without changing repository sources.
- Migration 0269 supports distinct candidate positions and indexed Lab references.
  Downgrade refuses to discard durable configuration or provenance records.

## Tool behavior

Each question may save one fixed response per tool in its optional **Tool behavior**
section. Choose a tool and edit its response values. Fields come from a current,
owned saved result when available, otherwise the tool's output schema. An example
response is needed when neither provides editable fields. Authoring never calls the
tool. **View JSON** shows the complete response read-only, including MCP envelopes.

All other tools run live under their normal assignments, permissions and approvals.
Mocks do not grant tool access. The saved response replaces every call to that tool
in the question, across turns and delegated agents, after normal input validation.
Mocked calls skip real tool/provider execution and approvals and are marked **Mocked**
in the execution timeline. Their results are not written to the live tool result cache.

Runs freeze tool identities, schema fingerprints and responses with their questions.
Set edits do not change old runs, reruns or Lab comparisons. A changed or unavailable
tool rejects the saved mock before dispatch; it never silently executes live instead.
Remove a saved mock with **Use live tool**, then save the question set to apply it.
