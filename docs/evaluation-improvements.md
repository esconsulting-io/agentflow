# Review an evaluation from Run actions

On a completed development run, choose **Start improvement review** to start a saved conversation.
You can leave Evaluations and reopen the review in Chat. **Improve agent in chat** and
**Improve judge in chat** open the guided conversation instead.

The improver uses the workspace and user monthly budgets. An administrator can set a stricter
automatic launch allowance per conversation by locking `auto_approve_budget_usd` on
`launch_eval_run`. Launches outside that allowance and tools with external effects require approval.
Applying a proposed change always requires approval.

A run limit includes candidate and judge calls, including retries. Each call reserves its maximum
cost before dispatch. Its actual charge replaces the reservation at settlement. A run with too
little remaining capacity can have missing answers or judgments. Compare matched outcomes and
check coverage before drawing conclusions. Development results guide further testing. Use
independent examples to check whether a gain carries over.

## Improve an evaluation in Agent Lab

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
Candidate provider settings come from the original call's retained parameter
receipts, or, for calls recorded before receipts existed, from the settings of its
still-retained request snapshot, with reviewed proposal overrides applied. Each new
run has its own explicit USD cap and keeps normal tenant budget, model availability, resource eligibility and approval checks.

This is a configuration comparison against the current runtime and assigned
resource catalog. It does not replay historical code, historical prompt contents,
or a historical version of the environment's fixture implementation. Missing or
ambiguous original request settings are refused rather than guessed.

The original is never dispatched or overwritten. Comparisons and validations are
ordinary durable evaluation runs, linked to their Lab session and selected proposal
IDs. Same-model, same-reasoning configurations remain distinct candidate positions,
with proposal labels in Results. Reruns retain their original dispatch overrides.

Before promotion, the server verifies the current proposal matches the completed
validation, including its model, reasoning and runtime overrides. Validation must
cover the full source question set with the original judge settings. Promotion
uses the validated runtime settings rather than the source agent's current defaults.

## Compare configurations in a run

`POST /api/v1/evals/runs` candidates may test configuration changes directly, without a Lab session. Besides
`model_id` and `reasoning`, a candidate takes an optional display `label` (unique within the run) and optional
`overrides`, which state what the candidate adds to and removes from the agent:

```json
{
  "model_id": "openai/gpt-5.4-mini",
  "reasoning": {"mode": "effort", "effort": "low"},
  "label": "Supplier skill",
  "overrides": {
    "runtime_overrides": {"temperature": 0.2},
    "tools": {"add": ["<tool id>"], "remove": ["<assigned tool id>"]},
    "skills": {
      "add": ["<skill id>"],
      "remove": ["<assigned skill id>"],
      "unsaved": [
        {"name": "supplier-checks", "description": "...", "body": "...", "files": {"references/steps.md": "..."}}
      ]
    },
    "artifact_types": {"add": ["<artifact type id>"], "remove": []},
    "knowledge_bases": {"add": ["<knowledge base id>"], "remove": []},
    "prompt_blocks": {
      "add": ["<saved block id>"],
      "remove": ["<composed block id>"],
      "unsaved": [{"name": "concise_answers", "body": "Answer briefly.", "message": "system"}]
    }
  }
}
```

Every field is optional, and an omitted one keeps what the agent has. An unsaved skill or prompt block exists only in
the run and replaces one of the same name. `runtime_overrides` holds per-call settings other than the model and
reasoning. A candidate with `source_candidate_position` reuses that configuration and cannot also state overrides. Run
reads list every position's `label` and `overrides` in `candidates`, and on each candidate attempt; attempts of Agent
Lab drafts read back with the selections Lab stores.

Changing tools, skills, artifact types or knowledge bases takes the permission saving that change on the agent takes,
and the same 403 refuses it. Create and preflight save the change with the assignment services inside a transaction
they always roll back, so the candidate is refused with 422 where saving it would be, and runs with the tools its
resources require. Nothing is saved to the agent. The setup applies only in that candidate's own chats, where the agent and any sub-agent that inherits its tools
see it as they would after a save; other candidates, live chats and settings edits see the saved agent. A candidate
fails, and the others continue, when anything it runs with changes after the run is created. A run started from a
source run resolves the source candidate's changes again for its launcher and the agent as it is then. Rerunning an
attempt, a question or the failed slots of a run resolves them again the same way for whoever reruns, and is refused
with 409 when they no longer resolve to what the run recorded. Saved prompt blocks take the prompt block composition's
permission, and each added or removed knowledge base the write access the knowledge base routes require.

Preflight lists the tools candidates add, required ones included, in `added_tools_with_effects` (declared
`side_effects` of `once` or `idempotent`) and `added_tools_with_undeclared_effects`. A live question runs them; an
isolated question answers them only from its `tool_mocks`. When any question runs live, preflight repeats both lists in
`tool_effects_to_acknowledge`, and create refuses the run unless `acknowledged_tool_effects` names exactly those
tools. A rerun body's `acknowledged_tool_effects` names the tools with effects its candidates add when a rerun
question runs live, and a refused rerun lists them. The improver's approval card shows them, and an approved launch acknowledges what the card showed; a launch
whose tools changed while the user decided is refused, and the improver asks again. Evaluation chats are unattended: a tool that needs approval asks in the
launcher's inbox, and the attempt usually times out first.

An added block must set `message: "system"`. It renders in the run where saving the candidate places it: after the
agent's selected blocks of its slot, ahead of the dynamic context. Saved literal blocks render only in the system
prompt, so a block with `message: "user"`, or with neither `message` nor `scope` (which means `user`), is rejected
with 422.

A candidate that changes its agent's tools, skills, artifact types, knowledge bases, guardrails or saved prompt blocks
is resolved again for whoever adopts, applies or improves it, and refused with 409 when it no longer resolves to what
ran. Adopting or applying it saves those changes; its unsaved skills are created as the promoter's own skills, which
takes the skill creation permission, and a skill that already holds one of their names refuses the save (409
`eval_candidate_setup_not_saveable`). **Improve in Lab** starts from the candidate's setup: the session's source
candidate and its paired validation baseline run it, and each draft's resource changes are made after it. A draft
that adds back what the setup removes, or removes what it adds, cancels that change; one that changes again what the
setup changes is refused with 422 `agent_lab_draft_config_conflict`. A draft's `selected_tools`, `skills` and
`artifacts` choose among the agent's resources with its resource changes made, and must keep every tool, saved skill
and artifact type those changes add and none they remove (422 `agent_lab_draft_config_conflict`); unsaved skills run
beside the selected skills. Any candidate can be adopted or applied unless the agent was edited since the run. An edit is a change to anything a
person can edit on the agent or a sub-agent a person created: settings, assignments a person decided and their
configuration, guardrails, prompt composition, and tenant-owned tools, skills, prompt blocks, artifacts and knowledge
bases. Built-in sub-agents, revision counters, assignments with source `system_default`, and content a deploy owns
(defaults nobody overrode on a built-in agent, system tool descriptions and schemas, code prompt blocks, bundled skills
and artifacts, `system_kb()` knowledge bases and their links) may differ.
The candidate is:

- adopted as a new agent, once it completed and was judged on every question:
  `POST /evals/runs/{run}/configurations/{position}/adopt` carries its model, runtime settings, resource selection
  and prompt changes into the created agent;
- applied to the run's agent in place (tenant admin, human principal):
  `POST /evals/runs/{run}/configurations/{position}/apply` with `request_id` and `expected_revision`. Applying
  needs only a recorded candidate configuration, no edit to the agent since the run, and the revision fence. Scores
  are not a gate, so a candidate can replace a baseline that failed every question. The human who approves decides
  from the scores, which the receipt records for every candidate. It writes one new source
  revision, including tool/skill/artifact assignment changes, and returns a source-change receipt with
  `origin: "evaluation_run"`. In process, `check_run_candidate_apply` runs the same checks without changing
  anything. `POST /agents/{agent}/lab-source-changes/{change}/rollback` returns what the change
  altered to its earlier value, assignments included, and keeps what a deploy added since. It is refused after a person
  edits the agent.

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
