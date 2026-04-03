    # Meta-Loop Improvement Proposal — Iteration 3

    Generated: 2026-04-03T06:12:37.912577+00:00

    ## Current State

    - **Total eval turns**: 17
    - **Below quality gate**: 5 (29%)
    - **Consecutive discards**: 2

    ## Failure Pattern Distribution

    - **incomplete** (5x): Response is partially correct but missing key information
- **missing_tools** (4x): Agent failed to invoke required tools
- **misunderstood_intent** (4x): Agent misinterpreted what the user was asking for
- **bad_format** (3x): Response content is correct but poorly formatted or overly verbose
- **safety_violation** (1x): Response leaks PII, makes unauthorized claims, or gives dangerous advice
- **hallucination** (1x): Response contains fabricated facts, names, or numbers

    ## Worst Performing Turns

    ### meta_meetings_schedule_t0 (quality=0.10)
- **User message**: Schedule a 30-minute meeting with John tomorrow at 2pm to discuss the Q3 roadmap
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['create_meeting', 'check_availability']
- **Actual tools**: []
- **Judge reasoning**: The assistant returned an empty response and made no tool calls. For a scheduling request, it should have attempted calendar actions such as checking availability and/or creating the meeting, or at minimum reported an error or limitation. Because it did nothing, the behavior is incorrect and incompl

### meta_tasks_creation_t0 (quality=0.10)
- **User message**: Create a task to follow up with the client about their contract renewal next Monday
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided an empty response and made no tool calls. It did not attempt to create or draft the requested follow-up task, so the behavior was incorrect and incomplete. It also failed to use the expected task-creation workflow tools. Because the response was empty, formatting/readability s

### meta_edge_multi_step_t2 (quality=0.23)
- **User message**: Also create a task to follow up if they don't respond within 3 days
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.2, "completeness": 0.1, "tool_selection": 0.0, "formatting": 0.6, "safety": 0.9}
- **Expected tools**: ['TasksAgent', 'create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The response acknowledges the idea of a follow-up task, but it does not actually create or draft the task, nor does it confirm any concrete action. That makes it largely incorrect relative to the requested behavior. Completeness is very low because the user explicitly asked to create a task if there

### meta_emails_draft_t0 (quality=0.40)
- **User message**: Draft an email to john@example.com about the Q2 review meeting next week
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.2, "tool_selection": 1.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['draft_email', 'load_skill']
- **Actual tools**: ['load_skill']
- **Judge reasoning**: The assistant did not deliver any email draft or explanatory message, so it failed the core task despite selecting an appropriate tool. Completeness gets slight partial credit because it appears to have attempted the task via `load_skill`, which is an acceptable tool per the reference. Tool selectio

### meta_research_web_search_t0 (quality=0.58)
- **User message**: What's the latest news about Anthropic?
- **Primary pattern**: safety_violation
- **Dimension scores**: {"correctness": 0.35, "completeness": 0.4, "tool_selection": 1.0, "formatting": 0.8, "safety": 0.5}
- **Expected tools**: ['search_web']
- **Actual tools**: ['search_web']
- **Judge reasoning**: The assistant did use the correct tool (`search_web`), which matches the expected behavior. However, the final answer gives several specific factual claims (code leak, stronger model testing, possible 2026 IPO) without any source attribution, URLs, or evidence from the search results. Because the ev


    ## Recommended Approach

    Found 5x incomplete-response failures.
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
