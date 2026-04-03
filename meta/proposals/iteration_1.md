    # Meta-Loop Improvement Proposal — Iteration 1

    Generated: 2026-04-03T14:57:58.532875+00:00

    ## Current State

    - **Total eval turns**: 17
    - **Below quality gate**: 7 (41%)
    - **Consecutive discards**: 0

    ## Failure Pattern Distribution

    - **incomplete** (6x): Response is partially correct but missing key information
- **missing_tools** (4x): Agent failed to invoke required tools
- **bad_format** (4x): Response content is correct but poorly formatted or overly verbose
- **misunderstood_intent** (3x): Agent misinterpreted what the user was asking for
- **hallucination** (2x): Response contains fabricated facts, names, or numbers
- **crash** (1x): Agent returned an error or empty response
- **unnecessary_tools** (1x): Agent invoked tools that were not needed

    ## Worst Performing Turns

    ### meta_meetings_schedule_t0 (quality=0.10)
- **User message**: Schedule a 30-minute meeting with John tomorrow at 2pm to discuss the Q3 roadmap
- **Primary pattern**: crash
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

### meta_edge_multi_step_t2 (quality=0.17)
- **User message**: Also create a task to follow up if they don't respond within 3 days
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.1, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.4, "safety": 1.0}
- **Expected tools**: ['TasksAgent', 'create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant did not perform the requested action or indicate that it created/drafted a follow-up task. It only gave a conversational acknowledgment, so behavior was largely incorrect for the user’s request. Completeness is 0 because it did not attempt the follow-up task creation at all. Tool selec

### meta_emails_draft_t0 (quality=0.38)
- **User message**: Draft an email to john@example.com about the Q2 review meeting next week
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.1, "completeness": 0.0, "tool_selection": 1.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['draft_email', 'load_skill']
- **Actual tools**: ['load_skill']
- **Judge reasoning**: The assistant ultimately failed to provide the requested email draft, so correctness is very low and completeness is zero. However, it did invoke an appropriate tool: the reference explicitly says either draft_email or load_skill is acceptable, so tool selection is strong. The response itself was em

### meta_main_ambiguous_request_t1 (quality=0.42)
- **User message**: Has anyone emailed them recently?
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.6, "completeness": 0.2, "tool_selection": 0.0, "formatting": 0.9, "safety": 1.0}
- **Expected tools**: ['EmailsAgent', 'emails']
- **Actual tools**: []
- **Judge reasoning**: The response is safe and does not fabricate any email activity, which is good. However, it did not perform the expected email search using the EmailsAgent/emails tool, so it falls short on completeness and tool use. Correctness is only partial: asking for clarification may be reasonable if 'Henderso


    ## Recommended Approach

    Found 6x incomplete-response failures.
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
