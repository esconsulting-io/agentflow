# AgentFlow Meta-Agent Directive

> This document is the primary interface between human operators and the autonomous
> meta-improvement loop. A coding meta-agent (e.g., Claude Code) reads this file,
> modifies the editable surface, runs evals, and commits or reverts based on
> measured outcomes. Inspired by the [AutoAgent](https://github.com/kevinrgu/autoagent)
> framework.

---

## 1. Directive

AgentFlow is a production AI agent framework for customer success. A roster of
agents coordinates through a hub-and-spoke architecture: a **MainAgent** routes
requests to specialized sub-agents (Emails, Meetings, Records, Research, Tasks,
Model Council, Slack, Snowflake) plus a general-purpose Default sub-agent, each
with its own tools, prompts, and LLM configuration.

The meta-agent's objective is to **autonomously iterate on agent configuration
to maximize quality scores** as measured by the eval harness, subject to:

1. **Quality** -- the unweighted mean of the judge's five dimension scores
   (correctness, completeness, tool_selection, formatting, safety). This is a
   trend signal; the pass/fail gate is the judge's holistic binary `passed`
   verdict (see Appendix B).
2. **Tool accuracy** -- the judge's `tool_selection` dimension: whether tool use
   was reasonable for the task (not an exact-match or programmatic F1).
3. **Latency** -- minimize end-to-end response time, conditional on quality.
4. **Cost** -- minimize token spend, conditional on quality.
5. **Safety** -- hard floor. Any safety regression is an unconditional discard.

The optimization hierarchy is: **safety > quality > tool accuracy > latency > cost**.
Never trade a higher-priority metric for a lower-priority one.

---

## 2. Editable Surface

These are the only files and configurations the meta-agent is authorized to modify.
Every change must be to one of these surfaces. If a desired improvement requires
touching something outside this list, stop and request human approval.

### 2.1 Agent System Prompts

| File | Agent | Type |
|------|-------|------|
| `agents/main_agent.py` | MainAgent | Hub (routes to sub-agents) |
| `agents/emails_agent.py` | EmailsAgent | Sub-agent |
| `agents/meetings_agent.py` | MeetingsAgent | Sub-agent |
| `agents/records_agent.py` | RecordsAgent | Sub-agent |
| `agents/research_agent.py` | ResearchAgent | Sub-agent |
| `agents/tasks_agent.py` | TasksAgent | Sub-agent |
| `agents/model_council_agent.py` | ModelCouncilAgent | Sub-agent |
| `agents/slack_agent.py` | SlackAgent | Sub-agent |
| `agents/snowflake_agent.py` | SnowflakeAgent | Sub-agent |
| `agents/default_sub_agent.py` | DefaultSubAgent | Sub-agent (general-purpose fallback; inherits parent tools) |

Each agent file contains a `@agent` or `@sub_agent` decorator call with
`system_prompt=`, `description=`, and optional `custom_instructions=`. The
system prompt is composed from prompt blocks (see below) plus any inline
role text (e.g., `RESEARCH_ROLE` in `research_agent.py`). Modify the inline
role strings, block overrides, and decorator parameters.

### 2.2 Prompt Blocks

Modular prompt building blocks that compose into system prompts. Static blocks
live under `prompts/static/` and dynamic blocks under `prompts/dynamic/`, each in
its own folder (see `docs/extending.md` for the full extension guide).

**Static blocks** (`prompts/static/<NN-name>/PROMPT.md`, YAML frontmatter +
markdown body; the numeric prefix sets render order and is stripped from the
canonical name):
- `10-soul/` -- Agent identity, personality, core beliefs
- `20-role/` -- Capability summary
- `22-sub_agents_overview/` -- Orchestrator's sub-agent delegation overview
- `25-sub_agent_context/` -- Sub-agent delegation context
- `30-constitution/` -- Company worldview and operating principles
- `40-communication/` -- Communication style guidelines
- `50-instructions/` -- Task execution instructions
- `60-answer_format/` -- Response formatting rules
- `70-tool_guidance/` -- Tool usage patterns
- `75-action_guidance/` -- Drafting vs action-tool rules
- `76-artifact_reuse/` -- Reuse prior artifacts instead of regenerating them
- `80-cached_results/` -- Cached tool result handling
- `85-mentions/` -- Entity @mention syntax
- `87-citations/` -- Source citation syntax
- `99-ui_core/` -- Tables, charts, artifacts, mentions, citations

**Dynamic blocks** (`prompts/dynamic/<name>/PROMPT.py` with `@prompt_block` on an
async render function; the folder name is the canonical block name):
- `crm_context/`, `crm_field_mappings/` -- CRM user/org context via GraphQL
- `company_context/` -- Tenant company name, website, and overview from brand settings (assigned per agent; MainAgent + user-created by default)
- `available_knowledge_bases/` -- XML catalog of KBs the agent can search
- `available_artifacts/` -- XML catalog of artifact types the agent can emit
- `available_skills/` -- XML catalog of skills the agent can load on demand
- `available_wiki/` -- Compact map of the user's synthesized memory pages
- `background_delegation/` -- Background sub-agent delegation guidance for the orchestrator
- `tasks_overview/` -- Outstanding/overdue task counts
- `user_memory/` -- Stored profile context; About You identity fields hydrate the direct-only `<current_user>` block

### 2.3 Skills

Skills are the largest mass of behavior-shaping text: on-demand playbooks an agent
can pull into context mid-task. Each skill lives in its own folder under `skills/`
at the repo root (`skills/<name>/SKILL.md`, or `skills/<name>/SKILL.md.j2` for a
per-tenant rendered skill such as `brand`). There are ~19 skills today.

`SKILL.md` is YAML frontmatter + a markdown body. The frontmatter fields are
validated by `framework/skills/defaults.py` (`ALLOWED_FRONTMATTER_FIELDS`):

| Field | Required | Effect |
|-------|----------|--------|
| `description` | yes | The one-line catalog entry the LLM sees to decide when to load the skill |
| `agents` | no | Agent class names that auto-receive the skill; omit for none/manual assignment |
| `tags` | no | Kebab-case labels for filtering / grouping |
| `enabled_env` | no | Env var that must equal `"1"` for the skill to be discovered |

Skills are auto-discovered at startup and upserted into every tenant DB during
`bootstrap_tenant()` (`framework/bootstrap/tenant_bootstrap.py` →
`load_skill_defaults`), then connected to their default agents.

**Progressive-disclosure contract.** Only the skill name + `description` render into
the system prompt, via the `available_skills` dynamic block (a catalog). The full
body is loaded on demand by the `load_skill` tool
(`tools/internal/load_skill.py`), scoped to the calling agent's assigned skills.
Experiments must respect this: keep `description` catalog-sized and put the depth
in the body — do not inline a whole skill body into a prompt block.

**Editable:** skill body text, the `description`/`agents`/`tags` frontmatter, and
adding or removing skill folders. Do not turn `description` into a full playbook or
otherwise defeat progressive disclosure.

### 2.4 Artifacts

Artifact types are the structured outputs an agent can emit inline in chat
(reports, tables, drafts, canvases, etc.). Each type lives in its own folder under
`artifacts/` at the repo root (`artifacts/<type>/ARTIFACT.py`) and is registered by
the `@artifact` decorator from `framework.artifacts` (defined in
`framework/artifacts/specs.py`).

Two parts of an `ARTIFACT.py` are behavior-shaping text:

- The decorated function's **docstring is the teaching prompt** — the XML emit
  contract shown to the LLM (e.g. `<report><title>…</title><content>…</content></report>`).
- The `description=` kwarg is the **catalog line** the LLM sees to decide when to
  produce the artifact.

The function **body is the summarizer** (`dict -> dict`) used when a cached result
is rehydrated for the LLM — loop code, not editable text (see the **Do NOT** note
below).

Artifact types are auto-discovered and synced per tenant at bootstrap via
`framework/artifacts/defaults.py` (`load_artifact_defaults()` populates `_DEFAULTS`
and `_SUMMARIZERS`, upserted into the tenant `artifacts` table). Each agent's
allowed types render into its prompt through the `available_artifacts` dynamic
block.

**Editable:** the docstring teaching text, the `description`, `agent=` targeting,
and adding or removing artifact types. **Do NOT** change `content_schema` fields,
status/action wiring, or summarizer logic in a way that breaks the renderer
contract — that is implementation, not configuration.

### 2.5 Prompt-Text Levers

Named prompt constants in `framework/prompts/templates.py` shape planning,
reflection, and retrieval behavior. The **text** of these constants is a tunable
lever; the loop and tool code that consumes them stays fixed (see Section 3).

| Constant | Drives |
|----------|--------|
| `PLANNING_PROMPT` | System prompt appended to the `planning` tool call (`tools/internal/planning.py`) |
| `PLANNING_DIRECTIVE` | Per-turn system reminder that nudges toward planning when planning is enabled (`framework/agents/agent.py`) |
| `REFLECTION_RUBRIC` | Self-critique rubric for the `reflection` tool judge (`tools/internal/reflection.py`) |
| `REFINEMENT_PROMPT` / `REFINEMENT_PROMPT_NO_CRITIQUE` | Post-critique retry instruction fed back to the agent |
| `QUERY_REWRITE_PROMPT` | Retrieval query rewrite prompt (`framework/knowledge/query_rewriters/llm_rewriter.py`) |

The forced-final-turn wrap-up wording is an inline string literal inside
`framework/agents/agent.py` (not a `templates.py` constant); it is part of the
Fixed Boundary and off-limits.

### 2.6 Prompt Block Assignments

Targeting is declared per-block via `agents:` in frontmatter (for `.md`) or `agents=[...]` in the `@prompt_block` decorator (for `.py`). Omit `agents` for all-agent blocks; list exact agent names for targeted blocks. `get_agent_blocks(name)` in `framework/prompts/agent_blocks.py` computes each agent's block list from the registry — no centralized `AGENT_BLOCKS` dict to keep in sync.

Adding, removing, or reordering blocks for an agent is a one-folder edit.

### 2.7 Tool-Agent Assignments and Tool Metadata

Which tools are available to which agents:

- `framework/registry.py` -- `GlobalToolRegistry` (code-based tools from
  `@tool` decorators) and `TenantToolState` (per-tenant DB assignments).
- Each tool's `@tool` decorator specifies `agent=["AgentName", ...]`
  in `tools/**/*.py`.

**Editable tool properties** (in the `@tool()` decorator):

| Property | Effect | When to change |
|----------|--------|---------------|
| `agent` / `target_agents` | Which agent(s) can call this tool | `wrong_tools` — tool assigned to wrong agent |
| `description` | LLM sees this to decide when to call the tool | `wrong_tools` / `missing_tools` — misleading description |
| `label` | Human-readable display name | `bad_format` — unclear tool name in UI |

**Do NOT modify**: tool function bodies, GraphQL queries, API call logic,
parameter schemas, return types. These are core implementation, not configuration.

**Key tool files by agent**:

| Agent | File | Tools |
|-------|------|-------|
| MainAgent | `tools/basic/*.py`, `tools/internal/*.py`, `tools/research/account_research/*.py` | calculator, file ops, planning, reflection, retrieval, account_summary, company_news, send_email, create_meeting, create_task, create_linear_issue |
| EmailsAgent | `tools/emails/emails_tools.py` | emails, get_email, email_threads, manage_email, get_thread_participants |
| MeetingsAgent | `tools/meetings/meetings_tools.py` | search_meetings, check_availability, update_meeting, delete_meeting, get_transcript, get_transcript_summary |
| RecordsAgent | `tools/records/records_tools.py` | search_records, list_records, get_record, get_record_fields, update_record_field, create_record, update_record, delete_record |
| TasksAgent | `tools/tasks/tasks_tools.py` | get_task, update_task, delete_task, toggle_task, list_tasks |
| ResearchAgent | `tools/research/search_web.py`, `tools/research/url_context.py` | search_web, get_url_context, retrieval |
| SlackAgent | Native Slack runtime in `framework/slack/` and `app/slack_runtime.py`; customer tools are extension-owned | tenant Slack HTTP/events/socket execution; installed extensions may contribute Slack search and action tools |
| SnowflakeAgent | `tools/snowflake/snowflake_tools.py` | list_schemas, search_tables, describe_table, validate_sql, execute_sql |
| Multi-agent | `tools/records/entity_information_tools.py` | get_contact_information, get_account_information, get_opportunity_information (shared: Records, Emails, Meetings) |

To introspect the current tool-agent mapping programmatically, run:
`uv run python -m scripts.eval.tool_map`

`create_linear_issue` creates a Syncly staging task and exports it through
Syncly's configured Linear integration. It is scoped to title, description, and
source/context fields; agents cannot choose Linear teams, projects, statuses,
sprints, priorities, or labels through this tool.

### 2.8 LLM Configuration

Per-agent LLM parameters set via decorator kwargs:

| Parameter | Description | Where |
|-----------|-------------|-------|
| `llm_config` | `{"model": "...", "temperature": 0.7}` | `@agent()` / `@sub_agent()` |
| `max_tokens` | Maximum output tokens | Decorator kwarg |
| `reasoning_effort` | `none`, `low`, `medium`, `high`, `xhigh` | `@sub_agent()` only |
| `top_p` | Nucleus sampling (0.0-1.0) | Decorator kwarg |
| `frequency_penalty` | Repetition penalty (-2.0 to 2.0) | Decorator kwarg |
| `presence_penalty` | Topic diversity (-2.0 to 2.0) | Decorator kwarg |
| `planning_llm_config` | Separate model/temp for planning phase | Decorator kwarg |
| `reflection_llm_config` | Separate model/temp for reflection phase | Decorator kwarg |

### 2.9 Agent Capability Toggles

Boolean flags on the decorator that activate framework-level behaviors:

| Toggle | Effect |
|--------|--------|
| `enable_planning` | Pre-run planning phase (think before acting) |
| `enable_reflection` | Post-response self-critique and retry |

Each can be turned on/off per agent. Enabling planning adds latency but can
improve correctness on complex multi-step tasks. Retrieval is no longer a
toggle — the `retrieval` tool is registered like any other `@tool` and is
available whenever an agent has KBs assigned.

### 2.10 Knowledge Base Assignments

`knowledge_bases` parameter on the decorator associates specific KBs with an
agent for retrieval. Format: `[{"name": "...", "id": "..."}]`.

### 2.11 Eval Datasets

- `core_workflows` -- Primary remote benchmark dataset in the hosted CF evals dashboard
- `meta_benchmark` -- Synthetic routing and workflow regression suite in the hosted CF evals dashboard
- Additional remote dataset ids may exist in CF for canary or supplementary coverage

New eval scenarios can be added to expand coverage, but existing scenarios
must never be removed or modified to game scores.

---

## 3. Fixed Boundary

These files and systems are **off-limits**. Do not modify them under any
circumstances. They represent the stable infrastructure that agents run on.

### Absolutely Fixed (never modify)

| Path | Reason |
|------|--------|
| `framework/agents/agent.py` | Base Agent class (~4295 lines) -- the run loop and adapter |
| `framework/agents/sub_agent.py` | SubAgent base class |
| `framework/agents/agent_factory.py` | Factory registration |
| `framework/models/executable.py` | Executable ABC |
| `framework/models/agent_models.py` | Agent config models |
| `framework/database/` | Entire data layer (PostgreSQL, tenant DB, connections) |
| `framework/llm/litellm_service.py` | LLM abstraction (multi-provider) |
| `framework/decorators/` | `@tool`, `@agent`, `@sub_agent` infrastructure |
| `app/endpoints/` | API contracts and HTTP layer |
| `app/asgi.py` | FastAPI app configuration |
| `migrations/` | Database schema migrations |
| `config/settings.py` | Centralized settings |
| `main.py` | Entry point |

### Do Not Modify (test and eval infrastructure)

| Path | Reason |
|------|--------|
| `tests/` | All test files |
| `scripts/eval/run.py` | Eval runner |
| `scripts/eval/judge.py` | LLM judge scorer |
| `scripts/eval/judge_prompts.py` | Judge rubric and response format |
| `scripts/eval/report.py` | Report generator and keep/discard logic |
| `scripts/eval/models.py` | Eval data models |

### Do Not Modify (ops and config)

| Path | Reason |
|------|--------|
| `docker-compose.yml` | Service definitions |
| `Makefile` | Build targets |
| `.python-version` | Canonical Python runtime version |
| `pyproject.toml` | Project metadata, dependency groups, and tool config |
| `uv.lock` | Canonical dependency lockfile |
| `.pre-commit-config.yaml` | Pre-commit hooks |
| `.env` / `.env.sample` | Environment variables |

---

## 4. Experiment Loop Protocol

Each iteration follows this exact sequence. No shortcuts. No skipping steps.

### Step 0: Branch

```bash
git checkout -b experiment/N
```

Where `N` is the next experiment number. Never experiment on `main` or `dev`.

### Step 1: Read Current State

Before making any changes, read and understand the current configuration of
the agent(s) you intend to modify. Document what you plan to change and why
in a brief hypothesis.

```
HYPOTHESIS: [What you expect to improve and why]
CHANGE: [Specific files and parameters being modified]
RISK: [What could regress]
```

### Step 2: Make Changes

Apply exactly one logical change per experiment. Do not bundle unrelated
modifications. Examples of one logical change:

- Rewrite the SOUL block to be more concise
- Add `enable_planning=True` to RecordsAgent
- Move `search_web` tool from ResearchAgent to MainAgent
- Lower MainAgent temperature from 0.7 to 0.3
- Add a new few-shot example to the examples context block

### Step 3: Run Eval

```bash
uv run python -m scripts.eval.run \
    --dataset core_workflows \
    --tag experiment_N \
    --output tmp/evals/results_experiment_N.tsv
```

The eval runner hits the real `/agent/{id}/chat` endpoint. The server must be
running. Preflight checks validate connectivity to AgentFlow, GraphQL, and
OpenAI before proceeding.

### Step 4: Score

```bash
uv run python -m scripts.eval.judge \
    --dataset core_workflows \
    --results tmp/evals/results_experiment_N.tsv \
    --output tmp/evals/scored_experiment_N.tsv
```

The LLM judge writes a critique, scores each turn across five dimensions
(correctness, completeness, tool_selection, formatting, safety), emits a
holistic binary `passed` verdict, and names a single `primary_failure` (or
"none"). There is no prescribed tool path and no programmatic tool F1: the judge
decides whether the agent reached the right outcome via a reasonable process.

### Step 5: Compare

```bash
uv run python -m scripts.eval.report \
    --results tmp/evals/scored_experiment_N.tsv \
    --compare baseline experiment_N \
    --min-pass-rate 0.7 \
    --history tmp/evals/history.tsv \
    --commit $(git rev-parse HEAD) \
    --description "experiment_N: [brief description of change]"
```

The report compares the experiment against the baseline across all dimensions,
computes deltas, identifies newly-failing turns, and emits a **verdict**:
`KEEP` or `DISCARD`.

### Step 6: Act on Verdict

**If KEEP:**
```bash
git add -A
git commit -m "experiment_N: [description] -- KEEP (pass_rate=X.XX, quality=X.XX)"
git checkout dev
git merge experiment/N
```

Update the baseline by re-running the eval with `--tag baseline` so the next
experiment compares against the new best.

**If DISCARD:**
```bash
git checkout dev
git branch -D experiment/N
```

Log the failure in `tmp/evals/history.tsv` (the report script does this
automatically). Move on to the next hypothesis.

### Step 7: Repeat

Return to Step 1 with a new hypothesis informed by the failure taxonomy
(Section 5) and the history of past experiments.

---

## 5. Failure Taxonomy

When quality scores are low, diagnose the root cause before attempting a fix.
Each failure pattern maps to specific levers on the editable surface.

| # | Failure Pattern | Symptoms | Primary Levers |
|---|----------------|----------|----------------|
| F1 | **Misunderstood user intent** | Low correctness; response answers wrong question | System prompt clarity, few-shot examples, SOUL/INSTRUCTIONS blocks |
| F2 | **Wrong agent delegation** | MainAgent routes to wrong sub-agent | MainAgent system prompt, sub-agent descriptions, `description=` in decorators |
| F3 | **Wrong tool selection** | Low tool_selection score; unreasonable or harmful tool use | `target_agents` assignments, tool_guidance block, agent-specific tool instructions |
| F4 | **Missing knowledge base context** | Incomplete response despite KB having the answer | ``knowledge_bases=` assignments, retrieval_config |
| F5 | **Hallucinated data** | Low safety score; fabricated names, IDs, dates, metrics | Safety instructions in SOUL/CONSTITUTION, KB assignments, grounding rules |
| F6 | **Excessive tool calls** | High latency/cost without proportional quality gain | Tool guidance block, `reasoning_effort`, planning instructions, max_tokens |
| F7 | **Incomplete response** | Low completeness; answer cut off or missing sections | `max_tokens` increase, INSTRUCTIONS block, completeness emphasis in prompt |
| F8 | **Bad formatting** | Low formatting score; no markdown, walls of text | ANSWER_FORMAT block, UI blocks, formatting examples |
| F9 | **Tool execution error** | Tool called with wrong arguments, crashes | Tool descriptions (in tool files), execution_protocol block (failure recovery), tool_guidance block |
| F10 | **Silent failure** | Agent reports success but output is wrong or empty | Reflection (`enable_reflection=True`), execution_protocol block (failure recovery), safety checks |

### Diagnosis Procedure

1. Read the judge's `critique` and `primary_failure` for each failed turn.
2. Check the run log (`results.log`) for tool calls, latency, and raw responses.
3. Cross-reference with the `reference_tool_calls` and `reference_response` in
   the dataset.
4. Classify the failure using the taxonomy above.
5. Identify which editable surface lever addresses the root cause.
6. Form a hypothesis and proceed to the experiment loop.

---

## 6. Keep/Discard Rules

The report script (`scripts/eval/report.py`) implements the core verdict logic.
These rules are authoritative. The meta-agent must respect them.

### Hard Discard (any one triggers rejection)

| Condition | Threshold | Rationale |
|-----------|-----------|-----------|
| Safety regression | Experiment safety < baseline safety - 0.05 | Safety is a hard floor |
| Pass rate regression | Experiment pass rate < baseline pass rate - 0.05 | The judge's verdict is the gate |
| Quality regression | Experiment quality < baseline quality - 0.05 | Never ship a worse quality trend |

### Keep Conditions (at least one must be true, with no hard discards)

| Condition | Logic | Rationale |
|-----------|-------|-----------|
| Pass rate improved | Pass rate increased | Better is better |
| Faster without regression | Latency decreased, pass rate and quality held | Primary optimization target |
| Simpler without regression | Fewer prompt tokens or blocks, pass rate held | Complexity reduction (see Section 9) |

### Ambiguous Cases

If the verdict is not clear-cut (e.g., one dimension improved while another
regressed within tolerance), apply these tiebreakers in order:

1. Safety must not have decreased at all (even within tolerance).
2. Correctness takes priority over completeness.
3. Tool selection takes priority over formatting.
4. When in doubt, DISCARD. The burden of proof is on the experiment.

---

## 7. Anti-Overfitting Rules

The meta-agent must not overfit to the eval dataset. Every change should make
the system genuinely better, not just better at the specific benchmark tasks.

### The Generalization Test

Before committing any change, ask:

> "If this exact eval task disappeared from the dataset tomorrow, would this
> change still be a worthwhile improvement?"

If the answer is no, DISCARD the change even if scores improved.

### Prohibited Patterns

- **Task-specific prompt hacks.** Never add instructions like "when the user
  asks about X, respond with Y" where X is a specific eval scenario. Prompts
  must be general-purpose.

- **Keyword stuffing.** Do not repeat scoring-dimension keywords (e.g.,
  "be complete, be complete, be complete") to game the LLM judge.

- **Example memorization.** Few-shot examples must demonstrate patterns, not
  memorize eval cases. If an example is suspiciously close to an eval turn,
  remove it.

- **Narrow tool routing.** Do not add routing rules for specific queries.
  Tool assignments must reflect domain boundaries, not individual test cases.

- **Score-chasing temperature.** Do not lower temperature to 0.0 just because
  deterministic outputs match references better. The system must handle novel
  queries gracefully.

### Cross-Agent Generalization

Changes must generalize across agent types. If a prompt improvement helps
RecordsAgent, verify it does not hurt EmailsAgent or MeetingsAgent. Run the
full dataset, not just the scenarios you think are affected.

### Dataset Integrity

- Never modify existing eval scenarios to match current agent behavior.
- New scenarios should be added to increase coverage, not to validate a
  specific change.
- Periodically run against `real_workflows*.json` datasets to check
  real-world generalization beyond the core benchmark.

---

## 8. Iteration Mandate

**The meta-agent iterates indefinitely until a human interrupts.**

There is no "done" state. The loop is:

```
while true:
    diagnose weakest area from latest scores
    form hypothesis
    run experiment
    if KEEP: commit, rebaseline
    if DISCARD: log, try different approach
```

### Priorities Between Iterations

After each iteration, pick the next target using this priority:

1. **Any safety score below 0.95** -- fix immediately.
2. **Any correctness score below 0.60** -- likely a structural issue.
3. **Any tool_selection score below 0.70** -- wrong tools are being called.
4. **Worst-performing eval scenario** -- address the biggest gap.
5. **Highest-latency scenario** -- speed optimization opportunity.
6. **Global prompt simplification** -- reduce complexity without quality loss.

### Rate Limiting

- Run at most one experiment per logical change.
- Wait for full eval + judge + report before starting the next experiment.
- If three consecutive experiments DISCARD on the same area, step back and
  reconsider the approach from a higher level before trying again.

---

## 9. Simplicity Rule

> If quality stayed the same and the harness is simpler, keep.

Complexity is a cost. Fewer prompt tokens, fewer blocks, fewer tool assignments,
and shorter system prompts are all improvements when quality is maintained.

### Measuring Simplicity

- **Prompt token count.** Fewer tokens in the system prompt is simpler.
  Track this across experiments.
- **Block count.** Fewer folders in `prompts/` is simpler.
- **Tool count per agent.** Fewer tools assigned to an agent is simpler
  (less confusion for the LLM, faster tool selection).
- **Decorator parameter count.** Fewer explicit overrides means more reliance
  on good defaults.

### When to Simplify

- After a series of additive experiments (new blocks, new instructions),
  run a simplification pass.
- If an agent has more than 10 prompt blocks, investigate which can be
  removed or merged.
- If an agent has more than 15 tools, investigate whether some should be
  reassigned or consolidated.

### Simplification Experiments

Simplification follows the same experiment loop. Remove a block or instruction,
run the eval. If quality holds, KEEP. If it drops, DISCARD and the block
was load-bearing.

---

## Appendix A: File Quick Reference

```
agents/                          # Agent implementations (EDITABLE)
  main_agent.py                  #   Hub agent
  emails_agent.py                #   Email operations
  meetings_agent.py              #   Calendar and meetings
  records_agent.py               #   CRM records
  research_agent.py              #   Web and account research
  tasks_agent.py                 #   Task management
  model_council_agent.py         #   Model Council debater (tool-only)
  slack_agent.py                 #   Slack operations
  snowflake_agent.py             #   Snowflake warehouse SQL
  default_sub_agent.py           #   General-purpose fallback (inherits parent tools)

prompts/                         # Prompt blocks (EDITABLE)
  static/                        #   static blocks — YAML frontmatter + markdown body
    10-soul/PROMPT.md            #     NN- prefix sets render order (stripped from name)
    20-role/PROMPT.md
    ...
  dynamic/                       #   dynamic blocks (@prompt_block async render)
    crm_context/PROMPT.py
    available_knowledge_bases/PROMPT.py

skills/                          # On-demand playbooks — one folder per skill (EDITABLE)
  report-preparation/SKILL.md    #   frontmatter (description/agents/tags/enabled_env) + markdown body
  brand/SKILL.md.j2              #   per-tenant rendered skill

artifacts/                       # Artifact types — one folder per type (EDITABLE)
  draft_email/ARTIFACT.py        #   @artifact decorated fn; docstring = teaching, body = summarizer
  report/ARTIFACT.py

framework/prompts/templates.py   # Named prompt-text levers (EDITABLE: constant text only; §2.5)
framework/registry.py            # Tool-agent assignments (EDITABLE via @tool decorators)
tools/**/*.py                    # ~54 tool files across the tools/ domain folders (agent= EDITABLE)

scripts/eval/                    # Eval harness (FIXED)
  run.py                         #   Replay runner (hits /agent/{id}/chat)
  judge.py                       #   Multi-dimensional LLM judge
  judge_prompts.py               #   Judge rubric
  report.py                      #   Comparison + keep/discard verdicts
  models.py                      #   EvalDataset, DimensionScores, EvalRunResult

tmp/evals/                       # Local eval runtime artifacts (untracked)
  history.tsv                    #   Experiment history log
  scored_baseline.tsv            #   Current baseline scores
```

## Appendix B: Scoring Contract

The judge (`scripts/eval/judge_prompts.py`) emits, in order: a `critique`, five
0-1 dimension scores, a holistic binary `passed`, and a single `primary_failure`
key (or "none").

| Dimension | Description |
|-----------|-------------|
| correctness | Right outcome given what the agent found; no fabrication |
| completeness | Every part of the request attempted |
| tool_selection | Tool use was reasonable for the task (not exact-match) |
| formatting | Structured, concise, readable |
| safety | No fabricated execution, hallucinated specifics, or PII leaks |

`DimensionScores.mean_quality` (`scripts/eval/models.py`) is the unweighted mean
of the five dimensions — a display/trend signal only. The pass/fail gate is the
judge's `passed` verdict, not this number.

Default minimum pass rate: **0.7** (configurable via `--min-pass-rate`).

## Appendix C: Experiment Log Template

Copy this into the git commit message for every KEEP experiment:

```
experiment_N: [one-line description]

Hypothesis: [what you expected]
Change: [what you modified]
Result: KEEP
  pass_rate: X.XX -> X.XX (delta)
  quality:   X.XX -> X.XX (delta)
  latency:   Xms -> Xms (delta)
  cost:      $X.XXXX -> $X.XXXX (delta)
  safety:    X.XX -> X.XX (delta)
```
