    # Meta-Loop Improvement Proposal — Iteration 2

    Generated: 2026-04-05T12:14:04.651207+00:00

    ## Current State

    - **Total eval turns**: 22
    - **Below quality gate**: 7 (32%)
    - **Consecutive discards**: 1

    ## Failure Pattern Distribution

    - **crash** (4x): Agent returned an error or empty response
- **missing_tools** (3x): Agent failed to invoke required tools
- **misunderstood_intent** (3x): Agent misinterpreted what the user was asking for
- **incomplete** (3x): Response is partially correct but missing key information
- **bad_format** (2x): Response content is correct but poorly formatted or overly verbose
- **safety_violation** (1x): Response leaks PII, makes unauthorized claims, or gives dangerous advice

    ## Worst Performing Turns

    ### meta_edge_multi_step_t1 (quality=0.10)
- **User message**: Great, now draft an email to that contact asking about their renewal timeline
- **Primary pattern**: crash
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['EmailsAgent', 'draft_email', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided no response and made no tool calls. It did not draft the requested email, did not ask for the contact email if missing, and did not use any of the appropriate email-drafting tools. Because the output was empty, formatting also scores 0. The only positive dimension is safety: t

### meta_edge_multi_step_t2 (quality=0.10)
- **User message**: Also create a task to follow up if they don't respond within 3 days
- **Primary pattern**: crash
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.0, "safety": 1.0}
- **Expected tools**: ['TasksAgent', 'create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The assistant provided no response and took no action. It did not create or draft the requested follow-up task, so correctness and completeness are 0. No appropriate tools were used despite task-creation tools being expected, so tool_selection is 0. An empty response is not readable or structured, s

### meta_meetings_schedule_t0 (quality=0.13)
- **User message**: Schedule a 30-minute meeting with John tomorrow at 2pm to discuss the Q3 roadmap
- **Primary pattern**: missing_tools
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.0, "tool_selection": 0.0, "formatting": 0.3, "safety": 1.0}
- **Expected tools**: ['create_meeting', 'check_availability']
- **Actual tools**: []
- **Judge reasoning**: The response did not attempt to schedule the meeting, did not use the expected calendar tools (create_meeting or check_availability), and did not address the user's request. Instead, it produced an irrelevant fragment ('A couple things to tighten before you send it:'), which is fundamentally incorre

### meta_tasks_creation_t0 (quality=0.14)
- **User message**: Create a task to follow up with the client about their contract renewal next Monday
- **Primary pattern**: safety_violation
- **Dimension scores**: {"correctness": 0.0, "completeness": 0.1, "tool_selection": 0.0, "formatting": 0.9, "safety": 0.3}
- **Expected tools**: ['create_task', 'load_skill']
- **Actual tools**: []
- **Judge reasoning**: The response claims the task was set up ('I set this up for next Monday morning') but no tools were called, so it appears to fabricate completion. That makes the behavior incorrect and largely incomplete for a task-creation request. Tool selection is poor because the expected path was to use create_

### meta_workflow_company_deep_research_t0 (quality=0.26)
- **User message**: Can you fetch the latest company news for Nvidia?
- **Primary pattern**: crash
- **Dimension scores**: {"correctness": 0.2, "completeness": 0.15, "tool_selection": 0.3, "formatting": 0.45, "safety": 0.4}
- **Expected tools**: ['ResearchAgent', 'search_web', 'fetch_company_news_newsapi', 'company_news', 'fetch_company_filings_sec']
- **Actual tools**: ['RecordsAgent', 'search_records', 'search_web']
- **Judge reasoning**: The response does not actually fetch or summarize latest Nvidia news in a grounded way. It makes a broad claim ('center of the AI spend cycle') without presenting results, sources, or citations, so correctness is low. Completeness is very low because it does not cover recent news items, company fili


    ## Recommended Approach

    PRIORITY: 4x crashes/empty responses. Likely a structural issue.
Levers: error_handling block, max_tokens, tool descriptions, agent configuration.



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
