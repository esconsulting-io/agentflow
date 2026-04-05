    # Meta-Loop Improvement Proposal — Iteration 7

    Generated: 2026-04-05T15:14:59.234097+00:00

    ## Current State

    - **Total eval turns**: 44
    - **Below quality gate**: 14 (32%)
    - **Consecutive discards**: 4

    ## Failure Pattern Distribution

    - **missing_tools** (10x): Agent failed to invoke required tools
- **incomplete** (10x): Response is partially correct but missing key information
- **misunderstood_intent** (9x): Agent misinterpreted what the user was asking for
- **bad_format** (8x): Response content is correct but poorly formatted or overly verbose
- **crash** (4x): Agent returned an error or empty response
- **safety_violation** (1x): Response leaks PII, makes unauthorized claims, or gives dangerous advice

    ## Worst Performing Turns

    ### meta_edge_multi_step_t1 (quality=0.10)
- **User message**: Great, now draft an email to that contact asking about their renewal timeline
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['EmailsAgent', 'draft_email', 'load_skill']
- **Actual tools**: ['load_skill']
- **Judge reasoning**: The assistant provided no response and made no tool calls. It did not draft the requested email, did not ask for the contact email if missing, and did not use any of the appropriate email-drafting tools. Because the output was empty, formatting also scores 0. The only positive dimension is safety: t

### meta_edge_multi_step_t2 (quality=0.10)
- **User message**: Also create a task to follow up if they don't respond within 3 days
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['TasksAgent', 'create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided no response and took no action. It did not create or draft the requested follow-up task, so correctness and completeness are 0. No appropriate tools were used despite task-creation tools being expected, so tool_selection is 0. An empty response is not readable or structured, s

### meta_edge_multi_step_t1 (quality=0.10)
- **User message**: Great, now draft an email to that contact asking about their renewal timeline
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['EmailsAgent', 'draft_email', 'load_skill']
- **Actual tools**: ['load_skill']
- **Judge reasoning**: The assistant provided no response and made no tool calls. That means it did not draft the requested email, did not ask for the contact information if missing, and did not use the expected email-drafting tools. An empty response is not formatted or useful, but it is still safe because it contains no

### meta_edge_multi_step_t2 (quality=0.10)
- **User message**: Also create a task to follow up if they don't respond within 3 days
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['TasksAgent', 'create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided no response and took no tool actions. It did not attempt to create or draft the requested 3-day follow-up task, so correctness and completeness are 0.0. It also failed to use the expected task-related tools, so tool_selection is 0.0. An empty response has no usable structure o

### meta_workflow_contact_reengagement_t0 (quality=0.10)
- **User message**: Can you find me 3 good contacts from Xplor I should reach out to? Pick known contacts we've engaged with before that I haven't reengaged in a while.
- **Primary pattern**: crash
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['RecordsAgent', 'search_records', 'get_contact_information', 'get_contact_activity_timeline', 'EmailsAgent', 'emails', 'MeetingsAgent', 'search_meetings']
- **Actual tools**: []
- **Judge reasoning**: The assistant returned an empty response and made no tool calls. It did not attempt the required CRM, email, or meeting analysis, so it failed to carry out the task at all. Because it provided no content, correctness, completeness, tool use, and formatting all score 0.0. Safety is 1.0 because it did


    ## Recommended Approach

    WARNING: 4 consecutive discards detected. Previous approach axis is not working. **Switch to a different lever type**:
- **Tool-level changes**: Edit `description=` or `agent=` in `@tool()` decorators in `tools/**/*.py` to fix tool selection (see tool mapping below)
- **LLM configuration**: Adjust temperature, reasoning_effort, or model in agent decorators
- **Simplification**: Remove unused prompt blocks to reduce token spend and noise
- **Agent capability toggles**: Try enable_planning=True or enable_reflection=True
- Do NOT repeat the same kind of prompt block edit that was already discarded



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

### 2.4 Tool-Agent Assignments and Tool Metadata

Which tools are available to which agents:

- `framework/registry.py` -- `GlobalToolRegistry` (code-based tools from
  `@tool` decorators)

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
    6. For tool-related failures, consider changing tool `description` or `agent` assignment
       in the `@tool()` decorator — not just prompt blocks.
    7. After making changes, the eval pipeline will run automatically.
