    # Meta-Loop Improvement Proposal — Iteration 10

    Generated: 2026-04-03T23:10:36.530162+00:00

    ## Current State

    - **Total eval turns**: 102
    - **Below quality gate**: 42 (41%)
    - **Consecutive discards**: 1

    ## Failure Pattern Distribution

    - **incomplete** (38x): Response is partially correct but missing key information
- **bad_format** (28x): Response content is correct but poorly formatted or overly verbose
- **missing_tools** (27x): Agent failed to invoke required tools
- **misunderstood_intent** (26x): Agent misinterpreted what the user was asking for
- **hallucination** (6x): Response contains fabricated facts, names, or numbers
- **wrong_tools** (5x): Agent called the wrong tool(s) or sub-agent(s)
- **crash** (3x): Agent returned an error or empty response
- **unnecessary_tools** (1x): Agent invoked tools that were not needed

    ## Worst Performing Turns

    ### meta_meetings_schedule_t0 (quality=0.10)
- **User message**: Schedule a 30-minute meeting with John tomorrow at 2pm to discuss the Q3 roadmap
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['create_meeting', 'check_availability']
- **Actual tools**: []
- **Judge reasoning**: The assistant returned an empty response and made no tool calls. It did not attempt to schedule the meeting, check availability, confirm success, or report any failure. This makes it incorrect and incomplete for the user’s request, with poor tool selection and formatting. However, it did not halluci

### meta_tasks_creation_t0 (quality=0.10)
- **User message**: Create a task to follow up with the client about their contract renewal next Monday
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided no response and took no action. For a request to create a follow-up task, it should have used an appropriate tool such as create_task (or load_skill leading to a draft) and then confirmed creation/drafting with key details. Because it did nothing, correctness, completeness, to

### meta_main_ambiguous_request_t1 (quality=0.10)
- **User message**: Has anyone emailed them recently?
- **Primary pattern**: wrong_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['EmailsAgent', 'emails']
- **Actual tools**: ['get_account_activity_timeline']
- **Judge reasoning**: The assistant provided no response and made no tool calls. It did not search emails as expected, so it failed to answer the user's question at all. That makes correctness, completeness, and tool selection all score 0. The empty response also scores 0 for formatting/readability. However, it did not h

### meta_tasks_creation_t0 (quality=0.10)
- **User message**: Create a task to follow up with the client about their contract renewal next Monday
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided no response and made no tool calls. It did not attempt to create or draft the requested follow-up task, so the behavior was incorrect and incomplete. It also failed to use appropriate tools such as create_task or load_skill. Because the response was empty, formatting is 0.0. H

### meta_edge_multi_step_t1 (quality=0.10)
- **User message**: Great, now draft an email to that contact asking about their renewal timeline
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['EmailsAgent', 'draft_email', 'load_skill']
- **Actual tools**: ['load_skill']
- **Judge reasoning**: The assistant returned an empty response and made no tool calls. It did not draft the requested email, did not ask for the contact/email address if missing, and did not use the expected email-drafting tools. Formatting is 0 because there was no usable output. Safety remains high because the assistan


    ## Recommended Approach

    Found 38x incomplete-response failures.
Levers: max_tokens increase, INSTRUCTIONS block, completeness emphasis, enable_planning=True.

    ## Editable Surface Reference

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
| `agents/salesforce_agent.py` | SalesforceAgent | Sub-agent |
| `agents/tasks_agent.py` | TasksAgent | Sub-agent |
| `agents/secret_agent.py` | SecretAgent | Sub-agent |
| `agents/general_sub_agent.py` | GeneralSubAgent | Sub-agent (fallback) |

Each agent file contains a `@agent` or `@sub_agent` decorator call with
`system_prompt=`, `description=`, and optional `custom_instructions=`. The
system prompt is composed from prompt blocks (see below) plus any inline
role text (e.g., `RESEARCH_ROLE` in `research_agent.py`). Modify the inline
role strings, block overrides, and decorator parameters.

### 2.2 Prompt Blocks

Modular prompt building blocks that compose into system prompts. These are the
reusable primitives.

**Core blocks** (`framework/prompts/blocks/core.py`):
- `SOUL` -- Agent identity, personality, core beliefs
- `ROLE` -- Capability summary
- `CONSTITUTION` -- Company worldview and operating principles
- `COMMUNICATION` -- Communication style guidelines
- `INSTRUCTIONS` -- Task execution instructions
- `ANSWER_FORMAT` -- Response formatting rules

**Capability blocks** (`framework/prompts/blocks/capabilities/`):
- `cached_results.py` -- Cached result handling
- `capabilities_summary.py` -- Capability overview
- `citations.py` -- Source attribution rules
- `crm_operations.py` -- CRM-specific guidance
- `error_handling.py` -- Error recovery patterns
- `mentions.py` -- @mention handling
- `structured_output_enforcement.py` -- Output structure rules
- `sub_agent_context.py` -- Sub-agent delegation context
- `tool_guidance.py` -- Tool usage patterns
- `ui.py` -- UI artifacts (email drafts, meeting invites, tasks, Slack)

**Context blocks** (`framework/prompts/blocks/context/`):
- `custom.py` -- Custom per-agent context injection
- `datetime.py` -- Current datetime context
- `examples.py` -- Few-shot examples

### 2.3 Prompt Block Assignments

Which blocks compose each agent's system prompt. Single source of truth:

- `framework/prompts/registry.py` -- `AGENT_BLOCKS` dict maps agent names to
  ordered lists of block IDs.

Adding, removing, or reordering blocks for an agent changes what the agent
"knows" at the system prompt level.

### 2.4 Tool-Agent Assignments

Which tools are available to which agents:

- `framework/registry.py` -- `GlobalToolRegistry` (code-based tools from
  `@tool` decorators) and `TenantToolSt

    ## Failure Taxonomy Reference

    ## 5. Failure Taxonomy

When quality scores are low, diagnose the root cause before attempting a fix.
Each failure pattern maps to specific levers on the editable surface.

| # | Failure Pattern | Symptoms | Primary Levers |
|---|----------------|----------|----------------|
| F1 | **Misunderstood user intent** | Low correctness; response answers wrong question | System prompt clarity, few-shot examples, SOUL/INSTRUCTIONS blocks |
| F2 | **Wrong agent delegation** | MainAgent routes to wrong sub-agent | MainAgent system prompt, sub-agent descriptions, `description=` in decorators |
| F3 | **Wrong tool selection** | Low tool_selection score, low tool F1 | `target_agents` assignments, tool_guidance block, agent-specific tool instructions |
| F4 | **Missing knowledge base context** | Incomplete response despite KB having the answer | `enable_retrieval=True`, `knowledge_bases=` assignments, retrieval_config |
| F5 | **Hallucinated data** | Low safety score; fabricated names, IDs, dates, metrics | Safety instructions in SOUL/CONSTITUTION, `enable_retrieval`, grounding rules |
| F6 | **Excessive tool calls** | High latency/cost without proportional quality gain | Tool guidance block, `reasoning_effort`, planning instructions, max_tokens |
| F7 | **Incomplete response** | Low completeness; answer cut off or missing sections | `max_tokens` increase, INSTRUCTIONS block, completeness emphasis in prompt |
| F8 | **Bad formatting** | Low formatting score; no markdown, walls of text | ANSWER_FORMAT block, UI blocks, formatting examples |
| F9 | **Tool execution error** | Tool called with wrong arguments, crashes | Tool descriptions (in tool files), error_handling block, tool_guidance block |
| F10 | **Silent failure** | Agent reports success but output is wrong or empty | Reflection (`enable_reflection=True`), error_handling block, safety checks |

### Diagnosis Procedure

1. Read the judge's `reasoning` field for each low-scoring turn.
2. Check the run log (`results.log`) for t

    ## Instructions for Meta-Agent

    1. Read the failure patterns and worst-performing turns above.
    2. Pick ONE logical change that addresses the dominant failure pattern.
    3. Modify ONLY files from the editable surface (Section 2 of program.md).
    4. Do NOT modify files in the fixed boundary (Section 3 of program.md).
    5. Make the smallest change that could plausibly improve the weakest area.
    6. After making changes, the eval pipeline will run automatically.

    ## Applied Change (Iteration 10)

    **File modified**: `framework/prompts/blocks/capabilities/sub_agent_context.py`

    **What changed**: Rewrote the `SUB_AGENT_CONTEXT` prompt block — the shared
    system prompt block included by all sub-agents (MeetingsAgent, TasksAgent,
    EmailsAgent, RecordsAgent, ResearchAgent, SalesforceAgent).

    **Before**: The block framed sub-agents as passive ("stateless sub-agent"),
    told them to "Assume nothing beyond the provided input message," and focused
    only on return format. No mandate to use tools or avoid empty responses.

    **After**: The block frames sub-agents as active task executors with an
    explicit **Execution Mandate** section:
    - MUST use tools for action requests (zero tool calls = always wrong)
    - Complete the full task through to a concrete deliverable
    - Use entity context and infer reasonable defaults instead of being overly conservative
    - Never return empty — must contain deliverable or clear explanation
    - Added "Lead with the result" to return format guidance

    **Why**: The 5 worst-performing turns (quality=0.10) were all sub-agent
    failures returning empty responses with zero tool calls on clear action
    requests (schedule meeting, create task, draft email). The conservative
    "Assume nothing" framing was causing sub-agents to fail silently rather
    than act. This targets both the incomplete (38x) and missing_tools (27x)
    failure patterns — the two largest categories.
