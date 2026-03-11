# Agentflow Architecture Audit

Date: 2026-03-10

## Scope
This audit covers the highest-leverage architectural seams in `agentflow`:

- agent orchestration and sub-agent delegation
- tool definition, validation, and execution contracts
- conversation persistence, replay, and DB write paths
- prompt construction, skill loading, and context shaping
- non-blocking/background execution and user-visible UX
- rollout, testing, and long-horizon simplification opportunities

Primary files reviewed:

- `framework/agents/agent.py`
- `framework/agents/tool_executor.py`
- `framework/agents/sub_agent.py`
- `app/endpoints/execution.py`
- `app/endpoints/conversations.py`
- `framework/services/conversation_service.py`
- `framework/services/execution_service.py`
- `framework/database/postgresql.py`
- `framework/agents/conversation_memory.py`
- `framework/tools/tool.py`
- `framework/decorators/tool.py`
- `framework/tools/clean_validation.py`
- `framework/registry.py`
- `framework/skills/registry.py`
- `tools/internal/load_skill.py`
- `framework/prompts/blocks/__init__.py`
- `framework/prompts/builder/prompt_builder.py`
- `framework/prompts/registry.py`
- `framework/batch/processor.py`
- `core/startup.py`

External benchmark references used during the audit:

- Anthropic skill authoring and progressive disclosure
- LangGraph persistence and checkpointing
- PydanticAI typed output contracts
- OpenAI Agents typed handoffs and history filtering

## Executive Summary
`agentflow` already has a strong skeleton:

- `conversation_parts` is close to a durable event log
- tools are mostly input-schema-driven already
- skills already use a progressive-disclosure model
- conversation summarization exists and is incrementally checkpointed
- sub-agents are treated as specialists rather than fully separate apps

The main problems are architectural, not feature-level:

1. There is no single owner for runtime state.
2. Persisted history is treated as canonical even though enriched turns are not faithfully replayable.
3. non-blocking jobs are persisted as if they are durable, but still run as in-process tasks
4. tool inputs are typed, but tool outputs and handoff outputs are not first-class contracts
5. prompt and tool surfaces are large enough that context pressure is already material
6. some conversation routes appear to be missing object-level access checks

The system is not far from a very solid architecture, but it needs sharper contracts and fewer duplicated paths.

## Measured Baseline
The numbers below were collected from the local `agentflow` app and the current tenant DB.

### Prompt And Tool Footprint
`tool_schema_tokens` below is the tokenized JSON serialization of the agent's runtime `tool_definitions`.

| Agent | Base prompt tokens | Tool schema tokens | Combined floor before history/runtime blocks |
| --- | ---: | ---: | ---: |
| `MainAgent` | 4,537 | 6,321 | 10,858 |
| `SalesforceAgent` | 1,120 | 2,472 | 3,592 |
| `TasksAgent` | 995 | 2,547 | 3,542 |
| `MeetingsAgent` | 754 | 3,529 | 4,283 |
| `EmailsAgent` | 957 | 3,629 | 4,586 |
| `RecordsAgent` | 1,063 | 3,099 | 4,162 |
| `ResearchAgent` | 523 | 1,839 | 2,362 |

Key takeaway:

- prompt bloat is already meaningful
- for `MainAgent`, tool definitions are larger than the base prompt itself
- the main context budget problem is not the skill catalog; it is the always-on prompt plus tool surface plus runtime context

### Available Skills Block Size
The runtime `available_skills` block is comparatively cheap.

| Agent | Catalog tokens |
| --- | ---: |
| `MainAgent` | 160 |
| `SalesforceAgent` | 117 |
| `EmailsAgent` | 155 |
| `MeetingsAgent` | 143 |
| `RecordsAgent` | 91 |

Key takeaway:

- the progressive-disclosure pattern is directionally correct
- the catalog itself is not the main prompt cost problem

### Skill Body Size

| Skill | Tokens |
| --- | ---: |
| `customer-communications-playbook` | 2,244 |
| `emails-agent-playbook` | 2,631 |
| `meetings-agent-playbook` | 1,721 |
| `records-agent-playbook` | 2,647 |
| `salesforce-agent-playbook` | 1,653 |

Key takeaway:

- loading a full skill is expensive enough that activation should be deliberate
- some playbooks likely still need another layer of decomposition into support files

### Conversation Store Shape
Current tenant DB snapshot:

- conversations: `118`
- active conversations: `118`
- total `conversation_parts`: `918`
- average parts per conversation: `7.78`
- p95 parts per conversation: `24.9`
- max parts in a conversation: `62`
- conversations with `>1000` parts: `0`

Part types:

- `agent`: `339`
- `user`: `289`
- `tool`: `246`
- `sub_agent`: `44`

Batch jobs:

- total jobs: `12`
- `sub_agent_async/completed`: `9`
- `tool_async/completed`: `2`
- `sub_agent_async/queued`: `1`

Payload sizes:

- `content`: avg `487 B`, p95 `1.94 KB`, max `15.4 KB`
- `output_data`: avg `1.04 KB`, p95 `4.85 KB`, max `91.2 KB`
- `enrichment_data`: avg `4.1 B`, p95 `4 B`, max `57 B`

Key takeaways:

- the current tenant does not yet have a long-history production-scale problem
- the `>1000` replay cap is a latent architecture defect, not a current live failure
- the largest payloads are tool outputs, not user text
- `enrichment_data` is almost empty in practice, which confirms it is not sufficient to reconstruct what the model saw
- there is at least one stale queued async sub-agent job, which supports the durability concern

## Current Runtime Shape
```mermaid
flowchart LR
chatUi[ChatUI] --> executionEndpoint[execution.py_chat_with_agent]
executionEndpoint --> contextBuild[request_context_and_enrichment]
executionEndpoint --> historyReplay[agent.py_rebuild_history]
contextBuild --> agentLoop[agent.py_do]
historyReplay --> agentLoop
agentLoop --> llmService[litellm_service]
agentLoop --> toolExec[tool_executor]
toolExec --> convParts[conversation_parts]
agentLoop --> convParts
toolExec --> batchProcessor[batch_processor]
batchProcessor --> convParts
convParts --> timelineView[conversations.py_timeline]
```

The high-level control flow is understandable, but responsibility is spread across too many layers:

- `execution.py` prepares state and persists the raw user turn
- `Agent._do()` owns the main LLM loop, memory pruning, and assistant persistence
- `ToolExecutor.execute()` owns tool/sub-agent lifecycles and mutates conversation history again
- `batch/processor.py` creates additional follow-up turns after async completion

This produces a system that works, but is hard to reason about end-to-end.

## Critical Findings

### 1. Conversation access control appears incomplete
Severity: Critical

Several conversation routes reportedly do not call `require_conversation_access()` before reading or mutating a conversation. Based on the audit, the affected paths include:

- `app/endpoints/conversations.py`
- `app/endpoints/execution.py`

Risk:

- an authenticated user who knows a `conversation_id` may be able to read, rename, or delete another user's conversation inside the same tenant

Why this matters:

- this is a correctness and data isolation issue, not just an architecture smell
- it should be treated as the highest-priority fix before deeper refactors

### 2. Canonical replay silently caps at 1,000 parts
Severity: Critical

`ConversationService.get_conversation_parts()` defaults to `limit=1000`, and that default is used by replay and timeline builders.

Risk:

- long conversations will silently lose older persisted state on reload
- timeline view, llm-format view, and future turn continuation can drift

Nuance:

- no current conversation exceeds 1,000 parts in the measured tenant
- this is still a structural defect and should be fixed before scale makes it user-visible

### 3. Non-blocking jobs are persisted as durable state but executed as in-process tasks
Severity: Critical

The runtime persists `tool_async` and `sub_agent_async` jobs, but execution still relies on `asyncio.create_task(...)`. The generic batch worker skips those operations.

Risk:

- process crash or restart can strand persisted jobs forever
- job tables imply durability that the runtime does not actually provide
- the stale queued async sub-agent job in the current DB is consistent with this concern

## High-Priority Architectural Findings

### 4. Persisted history is not faithful to the actual model input
Severity: High

`execution.py` treats persisted conversation parts as the canonical source of truth for existing conversations, but `Agent._rebuild_llm_history_from_parts()` explicitly cannot reconstruct enriched turns because `enrichment_data` is metadata-only.

Impact:

- reloads, background follow-ups, future turns, llm-format views, and some debug flows can run on lower-fidelity history than the original call
- this creates hidden behavior drift between the first turn and subsequent turns

### 5. Runtime state has no single owner
Severity: High

Conversation state is mutated across:

- `app/endpoints/execution.py`
- `framework/agents/agent.py`
- `framework/agents/tool_executor.py`
- `framework/batch/processor.py`

Impact:

- duplicated sequence handling
- repeated history pruning/remapping
- persistence concerns leaking into orchestration code
- harder reasoning about idempotency and replay

### 6. Timeline correctness depends on best-effort metric writes
Severity: High

The UI timeline builder depends on `execution_metrics`, but metric persistence failures are tolerated during runtime.

Impact:

- a live response can succeed while later timeline rendering fails
- UI correctness depends on a secondary persistence path that is not transactionally bound to the main turn

### 7. Persistence failures are tolerated during execution but can become hard replay failures later
Severity: High

Write failures in the main flow are sometimes logged and execution continues, but replay later enforces strict invariants about call IDs and tool/result pairing.

Impact:

- the system can look successful to the user in real time while leaving corrupted or partially reconstructible state behind

### 8. Sub-agents have multiple representations and multiple execution paths
Severity: High

Sub-agents exist simultaneously as:

- DB relationships
- in-memory agent registry entries
- tool-like wrapper schemas
- direct native execution paths inside `ToolExecutor`

Impact:

- schema drift
- persistence drift
- harder reasoning about handoff semantics

### 9. Tool instances are globally shared by name
Severity: High

The registry reuses existing tool instances when redecorating/reimporting a tool name.

Impact:

- stale function/schema/metadata can remain attached to the wrong logical tool
- correctness depends on import order and mutation behavior

### 10. Output contracts are not first-class
Severity: High

Inputs are validated through Pydantic-derived models, but outputs are only normalized into JSON-like values. Return types appear in descriptions, not in machine-validated contracts.

Impact:

- tool outputs are unstable for the model
- UI and orchestration code must tolerate many shapes
- sub-agent outputs are too generic to reason about safely

Related contract bugs already visible in code:

- code-defined tools preserve `Literal`/enum-style constraints reasonably well, but the UI-created JSON-schema import path only supports a conservative subset of schema features, so contract fidelity diverges by authoring path
- generated input models use `extra="forbid"` but not `strict=True`, even where validation comments claim "no auto-conversion"
- sub-agent approval metadata is stored on the class as `_approval_config`, but wrapper creation reads `approval_config` from `_agent_config`, so `require_approval=True` may not flow into the runtime wrapper path

## Medium-Priority Findings

### 11. Prompt/context shaping is directionally good but still inefficient
Severity: Medium

Good:

- skills already use progressive disclosure
- the available-skills catalog is small

Problems:

- some agents bake dynamic context into import-time prompts
- runtime blocks are broadcast too broadly
- some domain prompts duplicate their corresponding skills
- context budgeting is message-count-based in some places and user-payload-only in others
- some runtime prompt block builders can trigger live external/API calls during prompt assembly or preview, which couples prompt generation to service auth and availability

### 12. The active tool surface is large enough to materially affect context and behavior
Severity: Medium

`MainAgent` exports 36 runtime tools and about 6.3k schema tokens before conversation history or runtime context.

Impact:

- tool choice becomes noisier
- wrong-tool calls are more likely
- prompt budgets are consumed by definitions before actual work begins

### 13. Write amplification is significant
Severity: Medium

One tool-rich turn can fan out into:

- user message insert
- multiple assistant segment inserts
- tool/sub-agent start rows
- completion updates
- interaction-event rows
- execution metrics row
- conversation metadata update
- memory checkpoint writes

Impact:

- higher latency
- more DB transaction overhead
- more places for partial failure

### 14. Background completion UX is expensive and indirect
Severity: Medium

Async completions produce:

- original execution part state
- batch job state
- hidden synthetic user message
- visible assistant follow-up

Impact:

- cost and latency from a second root-agent turn
- harder timeline semantics
- duplicated storage and replay logic

### 15. Prompt bloat is driven more by always-on prompt blocks than by the skill catalog
Severity: Medium

This is important because it changes the remediation strategy:

- do not blame skills first
- reduce base prompt size, duplicate guidance, and tool exposure first

## Area-by-Area Recommendations

### Orchestration And Runtime Control
Create a single runtime owner, such as `ConversationRuntime` or `ExecutionSession`, responsible for:

- loading replay state
- reserving and tracking seq blocks
- appending user, assistant, tool, and background events
- exposing a single mutable LLM history view
- handling checkpoint and metric commit decisions

Desired effect:

- `execution.py` becomes ingress-only
- `Agent._do()` becomes an orchestration loop, not a persistence coordinator
- `ToolExecutor` becomes an executor against runtime state rather than another state owner

### Tool Contracts
Adopt a canonical contract model:

```python
class InvocationOptions(BaseModel):
    blocking: bool = True
    model: str | None = None
    temperature: float | None = None
    reasoning_effort: str | None = None

class ToolContract(BaseModel):
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel] | None = None
```

Design principles:

- separate business input from transport/runtime options
- use strict input models at the same boundary that emits the LLM-facing schema
- make output schemas first-class for high-value tools
- validate final outputs before persistence and before model re-entry
- stop relying on prose-only return descriptions for core tools

### Sub-Agent Handoffs
Move from generic `message: str` handoffs to typed specialist contracts.

Example direction:

```python
class ResearchHandoff(BaseModel):
    task: str
    target_company: str | None = None
    freshness_days: int | None = None

class ResearchResult(BaseModel):
    summary: str
    findings: list[dict]
    citations: list[dict]
```

Borrow from OpenAI Agents:

- typed input schema per handoff
- optional context/history filtering
- conditional exposure
- explicit distinction between handoff and tool call
- shared approval behavior across sync, async, and direct handoff paths

### Persistence And Replay
The current event-log direction is good, but the target model should be cleaner:

1. `conversations` stores identity, ownership, title, active state, and the seq cursor.
2. `conversation_parts` or a successor event table stores canonical replayable events without hidden default truncation.
3. root agent runs, tool runs, and sub-agent runs get first-class execution records rather than reconstructing some of them from segments and metrics.
4. exact model-visible normalized turn input is persisted separately from raw user text.
5. mutable conversation state like `last_response_id` and memory checkpoints moves out of generic JSON metadata into explicit state tables or well-scoped compare-and-set paths.

Borrow from LangGraph:

- checkpointed thread state
- pending-write semantics
- explicit durable resume points
- better separation between durable execution state and replay projections

### Skills And Prompt Loading
The current skill model is already close to Anthropic's recommended shape. Preserve the pattern but harden it:

- keep `available_skills` metadata cheap
- keep `SKILL.md` as the activation layer
- move bulky examples and references into support files more aggressively
- runtime-enforce skill metadata such as allowed tools when useful
- avoid baking dynamic blocks like datetime and knowledge bases into import-time prompts
- keep prompt-preview and runtime block assembly pure where possible; external lookups should be explicit rather than an accidental side effect of prompt construction

### Async Execution And UX
Decide which of the following models is real:

- truly durable async jobs with claim/retry/resume via workers
- explicitly process-local background tasks

Do not keep a hybrid that persists jobs while only actually executing them in-process.

User-visible improvements:

- one task lifecycle model: queued, running, completed, failed, cancelled
- less synthetic hidden state
- clearer linkage between the original call and the completion update
- lighter-weight completion rendering for background jobs instead of a second full assistant run when possible

## Target Architecture
```mermaid
flowchart LR
chatUi[ChatUI] --> ingress[execution.py_ingress]
ingress --> runtime[ConversationRuntime]
runtime --> promptAssembler[PromptAssembler]
runtime --> replayStore[ReplayStore]
promptAssembler --> llmLoop[AgentLoop]
llmLoop --> contractExec[ContractAwareToolExecutor]
contractExec --> replayStore
llmLoop --> replayStore
contractExec --> durableJobs[DurableJobWorker]
durableJobs --> replayStore
replayStore --> timelineProjection[TimelineProjection]
replayStore --> llmProjection[LLMProjection]
```

Properties of the target state:

- one owner of turn state
- one canonical projection path for replay
- one explicit async execution model
- typed inputs and typed outputs for important tools and handoffs
- smaller model-visible context

## External Patterns Worth Adopting

### Anthropic
Keep:

- concise skill metadata
- load full skills only on activation
- load support files on demand

Adopt more fully:

- much smaller base prompt
- stricter separation between always-on context and activation context

### LangGraph
Adopt selectively:

- checkpoint-style persisted execution boundaries
- more explicit durable resume semantics
- separation between current thread state and derived views

Do not copy blindly:

- graph abstraction should only be introduced if it simplifies this codebase rather than adding another layer

### PydanticAI
Adopt:

- first-class output contracts
- validation of agent and tool outputs
- clearer distinction between model input and programmatic context

### OpenAI Agents
Adopt:

- typed handoff inputs
- optional history filtering for delegated work
- more declarative handoff semantics

## Recommended Priority Order

1. Fix conversation access control gaps.
2. Fix async durability semantics or remove the false durability layer.
3. Remove the hidden 1,000-part replay cap.
4. Decide and implement the canonical replay contract for enriched turns.
5. Introduce first-class tool and handoff output contracts.
6. Reduce `MainAgent` prompt and tool surface.
7. Collapse duplicated background follow-up state.
8. Simplify bootstrap, registry ownership, and sub-agent loading.

## Conclusion
`agentflow` does not need a wholesale rewrite. It needs a clearer contract at every boundary:

- what the model sees
- what the DB persists
- what async work guarantees
- what a tool or handoff must return
- what the user should see in the timeline

The biggest win is not “more agentic behavior.” It is making the system more honest:

- honest replay
- honest durability
- honest contracts
- honest runtime ownership

That will improve reliability, simplify the code, and make future UX improvements much easier.
