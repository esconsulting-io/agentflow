# Agentflow Remediation Backlog

Date: 2026-03-10

This backlog turns the architecture audit into an execution plan. It is intentionally opinionated and ordered by risk reduction first, then simplification, then longer-horizon redesign.

## Priority Summary

### P0
- fix conversation access control gaps
- fix non-blocking job durability semantics
- remove replay truncation defaults

### P1
- define the canonical replay contract for enriched turns
- introduce a single runtime state owner
- stabilize tool and sub-agent contracts

### P2
- shrink prompt and tool surfaces
- reduce write amplification and background-state duplication
- simplify startup and registry ownership

### P3
- add deeper evals, architecture regression checks, and rollout instrumentation

## Backlog

### P0.1 Secure conversation routes
Why:

- this is the only clearly security-sensitive finding in the audit
- architecture work should not proceed while access control is uncertain

Target files:

- `app/endpoints/conversations.py`
- `app/endpoints/execution.py`

Tasks:

- audit every route that accepts `conversation_id`
- require `require_conversation_access()` consistently for reads, updates, deletes, and debug endpoints
- add tests for unauthorized read, rename, llm-format access, and deletion attempts

Success criteria:

- all conversation endpoints enforce object-level access
- security regression tests exist and pass

### P0.2 Make async execution honest
Why:

- persisted async job state currently over-promises durability

Target files:

- `framework/agents/tool_executor.py`
- `framework/batch/processor.py`
- `framework/workers/batch_worker.py`
- `framework/batch/job_store.py`

Decision:

- choose one model only

Option A:

- durable worker-backed async jobs with claim/retry/resume

Option B:

- process-local background execution with no persistent queued-job illusion

Recommended:

- choose Option A

Tasks:

- make worker execution own `tool_async` and `sub_agent_async`
- ensure queued jobs are claimable after process restart
- add stale-job recovery and timeout handling
- remove in-process-only assumptions from user-visible status

Success criteria:

- queued async jobs survive restart
- a job cannot remain permanently queued without a recovery path
- one lifecycle model is visible in the code and the UI

### P0.3 Remove hidden replay truncation
Why:

- replay correctness should never depend on a default page size

Target files:

- `framework/services/conversation_service.py`
- `framework/database/postgresql.py`
- `framework/agents/agent.py`
- `app/endpoints/conversations.py`

Tasks:

- remove implicit `limit=1000` use from canonical replay paths
- introduce explicit pagination APIs where pagination is intended
- keep replay readers unbounded or cursor-driven by design

Success criteria:

- canonical replay and timeline paths never silently truncate
- pagination is explicit, not accidental

## P1 Workstream: Canonical Replay And Runtime Ownership

### P1.1 Define the replay contract
Why:

- the current DB state does not fully represent what the model saw

Target files:

- `app/endpoints/execution.py`
- `framework/agents/agent.py`
- `framework/prompts/context_aggregation.py`
- `framework/services/conversation_service.py`

Decision:

- persist exact normalized model-visible turn input, or
- explicitly declare replay approximate and stop treating it as canonical

Recommended:

- persist exact normalized turn input for root runs

Tasks:

- define a `turn_input` or equivalent persisted artifact
- store raw user message separately from model-visible enriched input
- update replay to prefer persisted normalized turn input

Success criteria:

- replayed LLM history matches the original input contract
- llm-format view becomes trustworthy

### P1.2 Introduce a single runtime owner
Why:

- runtime state is currently split across endpoint, agent, tool executor, and batch flows

Target files:

- `app/endpoints/execution.py`
- `framework/agents/agent.py`
- `framework/agents/tool_executor.py`
- `framework/services/execution_service.py`

Recommended abstraction:

- `ConversationRuntime` or `ExecutionSession`

Responsibilities:

- seq reservation
- current-turn state
- mutable LLM history
- persistence helpers
- metric aggregation
- checkpoint coordination

Success criteria:

- only one component owns turn mutation
- tool executor mutates runtime state through that abstraction
- endpoint logic becomes ingress-focused

### P1.3 Stabilize root-run persistence
Why:

- tool and sub-agent runs are persisted more explicitly than root agent runs

Recommended direction:

- add a first-class execution record for root agent runs, tool runs, and sub-agent runs

Possible target:

- `execution_runs`

Suggested fields:

- `run_id`
- `conversation_id`
- `parent_run_id`
- `run_type`
- `status`
- `started_at`
- `completed_at`
- `duration_ms`
- `model`
- `token_metrics`
- `result_pointer`

Success criteria:

- assistant turn state is not reconstructed indirectly from unrelated tables

## P1 Workstream: Tool And Handoff Contracts

### P1.4 Add output schemas for high-value tools
Why:

- output stability matters more than free-text return hints

Target files:

- `framework/tools/tool.py`
- `framework/decorators/tool.py`
- `framework/tools/result_serialization.py`
- representative tools in `tools/`

Recommended scope for first wave:

- `run_soql_query`
- `search_web`
- `deep_research`
- `get_transcript`
- core task tools
- core records tools

Tasks:

- support `output_model` or `output_schema`
- make generated input models truly strict rather than relying on coercive validation
- validate final outputs before re-entry into the agent loop
- separate app-visible raw output from model-visible summarized output where needed

Success criteria:

- high-value tools have documented and validated output contracts
- the model sees smaller and more stable result payloads

### P1.5 Unify sub-agent handoffs
Why:

- sub-agents currently mix wrapper schemas and native execution

Target files:

- `framework/agents/sub_agent.py`
- `framework/agents/tool_executor.py`
- `framework/batch/processor.py`
- `framework/agents/agent_factory.py`

Tasks:

- create one handoff execution path
- support typed handoff input models
- support typed handoff output models
- add optional context/history filters for delegated work
- repair `require_approval` plumbing so wrapper and native handoff paths enforce the same approval contract
- either honor per-call handoff override fields such as `model` and `temperature` end-to-end or remove them from exposed schemas
- stop keying special behavior off `MainAgent`

Success criteria:

- sub-agent behavior is defined once
- sync and async handoff flows honor the same contract
- handoff behavior is configuration-driven, not hard-coded

### P1.6 Clean up tool registry semantics
Why:

- name-based shared tool reuse risks stale contracts

Target files:

- `framework/registry.py`
- `framework/decorators/tool.py`

Tasks:

- define canonical tool identity
- ensure redecorated tools refresh all relevant metadata
- verify retry configuration is actually wired into runtime tools
- improve schema fidelity for UI-created tools

Success criteria:

- no stale tool function/schema reuse by accident
- code-defined and UI-defined tools have predictable contract behavior

## P2 Workstream: Prompt, Skills, And UX

### P2.1 Shrink the always-on prompt
Why:

- `MainAgent` already burns roughly 4.5k tokens before tool schemas and history

Target files:

- `agents/main_agent.py`
- `agents/salesforce_agent.py`
- `agents/meetings_agent.py`
- `agents/emails_agent.py`
- `agents/records_agent.py`
- `framework/prompts/blocks/__init__.py`
- `framework/prompts/registry.py`

Tasks:

- remove dynamic blocks from import-time prompts
- avoid duplicated domain guidance between base prompt and skills
- split verbose blocks into smaller capability-specific blocks
- make tool exposure more dynamic by turn
- keep prompt preview/runtime block assembly free of implicit external API calls unless explicitly requested

Success criteria:

- `MainAgent` base prompt floor drops materially
- prompt growth is easier to reason about

### P2.2 Make skills more activation-friendly
Why:

- some skill bodies are large enough to deserve another disclosure layer

Target files:

- `skills/emails-agent-playbook/SKILL.md`
- `skills/meetings-agent-playbook/SKILL.md`
- `skills/customer-communications-playbook/SKILL.md`
- `framework/skills/registry.py`

Tasks:

- keep `SKILL.md` focused on overview and invocation guidance
- move examples, templates, and references into support files
- consider enforcing `allowed-tools` at runtime for high-risk skills

Success criteria:

- lower activation cost
- clearer distinction between overview and detailed references

### P2.3 Simplify background completion UX
Why:

- the current hidden-user-message pattern is expensive and indirect

Target files:

- `framework/batch/processor.py`
- `app/endpoints/conversations.py`

Tasks:

- evaluate representing completions as explicit background events first
- only trigger a second assistant turn when user-facing synthesis is actually needed
- avoid duplicating the same completion state in too many stores

Success criteria:

- async completions are clearer in the UI
- background updates use less hidden state and fewer duplicated writes

## P2 Workstream: DB And Write Amplification

### P2.4 Reduce transaction fan-out
Why:

- a single turn currently commits many small writes

Target files:

- `framework/database/postgresql.py`
- `framework/services/execution_service.py`
- `framework/services/conversation_service.py`

Tasks:

- identify write groups that can be batched safely
- reduce read-before-write patterns when duration/status can be derived otherwise
- stop using generic metadata merges where explicit state paths are better

Success criteria:

- fewer commits per turn
- fewer partial-failure windows

### P2.5 Move mutable state out of generic metadata
Why:

- conversation state is over-coupled inside `extra_metadata`

Recommended target:

- explicit `conversation_state` or similarly scoped state records

Tasks:

- isolate `last_response_id`
- isolate summary checkpoint state
- keep compare-and-set semantics for mutable state

Success criteria:

- less key clobbering risk
- easier concurrent updates

## P3 Workstream: Testing, Evals, And Rollout

### P3.1 Add architecture regression tests
Add or expand coverage for:

- unauthorized conversation access
- long-thread replay beyond current small-tenant data
- sync and async sub-agent durability
- tool output contract validation
- handoff input/output validation
- timeline rendering with missing metrics
- replay behavior after partial persistence failure

Target existing test anchors:

- `tests/unit/framework/test_conversation_memory_manager.py`
- `tests/component/endpoints/test_conversation_views_consistency.py`
- `tests/unit/tools/test_tool_execution_contract.py`
- `tests/unit/framework/test_skill_targeting.py`
- `tests/integration/test_sub_agent_history_db_contract.py`

### P3.2 Add operational evals
Suggested eval set:

- prompt token budget regression
- tool schema budget regression
- replay fidelity eval
- background job recovery eval
- model-visible output bloat eval
- user-visible timeline coherence eval

### P3.3 Roll out in slices
Recommended rollout sequence:

1. security fixes
2. async durability contract
3. replay cap removal
4. replay contract redesign
5. output schema and handoff contract rollout
6. prompt/tool-surface slimming
7. background UX simplification
8. DB write-path cleanup

## Suggested Calendar

### Weeks 1-2
- P0 security, async durability, replay cap removal
- architecture measurements and instrumentation

### Weeks 3-4
- replay contract and runtime owner
- output schemas and handoff contract prototype

### Weeks 5-6
- prompt/tool-surface reduction
- skills restructuring
- async UX redesign

### Weeks 7+
- write-amplification cleanup
- deeper evals
- follow-on simplification and deletion passes

## Definition Of Done
A workstream is only complete when:

- the runtime contract is simpler than before
- the persistence model is more honest than before
- tests cover the new invariant
- user-visible behavior is unchanged or improved
- old duplicated paths are removed, not left in place

## What Not To Do

- do not add more fallback logic to paper over replay drift
- do not preserve fake durability for async jobs
- do not add more prompt text before reducing always-on prompt weight
- do not introduce output schemas for every tool at once; start with the highest-value tools
- do not keep both the old and new sub-agent models alive longer than necessary
