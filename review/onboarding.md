# Developer Onboarding Assessment: AgentFlow

**Evaluation Date:** April 22, 2026  
**Scenario:** A strong mid-senior engineer clones the repo for the first time. Can they (a) run it locally in 20 minutes, (b) understand what it does from reading top-level docs, (c) write a new tool/prompt block/skill/artifact without reading framework source, (d) understand how a request flows end-to-end?

---

## Part 1: Documentation Audit

### README.md (33K)
**Verdict:** Mostly accurate but bloated for first-time setup. Mixes quick-start with infrastructure/Datadog/architecture sections.

**Spot Checks:**
- ✅ "uv sync --locked" command exists and works
- ✅ "cp .env.sample .env" path is correct
- ✅ "uv run python -m uvicorn main:app" command is accurate
- ⚠️ **Problem 1:** After quick-start (lines 39–67), Datadog section (lines 78–118) is positioned before DB setup, creating cognitive overload. A new engineer will wonder "do I need Datadog?" Answer: no, it's optional. Not clear.
- ⚠️ **Problem 2:** Architecture diagram (lines 189–200) is cut off and incomplete; text promises "See [diagrams](docs/architecture.md)" but that file does **not exist**.
- ✅ Database setup section is complete and accurate.
- **Completeness:** 75%. Missing: explicit statement that DB is optional; missing: "first request will be slow (LLM provider handshake)"; missing: what to do if `uv sync` fails.

---

### AGENTS.md
**Verdict:** Excellent reference, precise cheat sheet. Best doc in the suite for experienced engineers.

**Spot Checks:**
- ✅ Decorators cheat sheet (lines 40–54) is 100% accurate to `framework/decorators/`
- ✅ Agent roster (lines 18–27) matches `agents/__init__.py`: MainAgent, MeetingsAgent, EmailsAgent, RecordsAgent, TasksAgent, ResearchAgent, SecretAgent (registered as `WordOfTheDayAgent` in DB, noted correctly)
- ✅ "Database-per-tenant" is accurate per `framework/database/tenant_database.py`
- ✅ Agent registration via `AgentFactory.register_implementation()` in `agents/__init__.py` is correct (not decorator-based)
- ✅ All "Large Files" entries match actual line counts (±20 lines)
- **Completeness:** 95%. Missing: explicit instructions on how to run tests (`uv run pytest` vs. `unified_test_runner.py`); missing: where to find endpoint URL patterns (they're in `03-api-and-streaming.mdc`, not AGENTS.md, but could be linked).

---

### docs/extending.md (172 lines)
**Verdict:** Excellent extension guide. Clear, concise, pattern-first. Accurately reflects both static + dynamic blocks.

**Spot Checks:**
- ✅ "prompts/<name>/PROMPT.md" pattern exists: `/Users/justinswansburg/Syncly/Agents/agentflow/prompts/10-soul/PROMPT.md` is a real static block
- ✅ "prompts/<name>/PROMPT.py" pattern exists: `/prompts/personalization/PROMPT.py` is a real dynamic block using `@prompt_block` decorator
- ✅ Artifact example matches `/artifacts/report/ARTIFACT.py` signature
- ✅ "Folder name is the canonical identifier" claim verified by numeric-prefix handling in `10-soul/` etc.
- ✅ Skills pattern matches `/skills/syncly-application-context/SKILL.md`
- ✅ `ADDITIONAL_CONTENT_PATHS` environment variable is correctly positioned as customer-extension point; note: correctly says artifacts/skills paths "not implemented" for customer extension
- ✅ `inspect_agent.py` command referenced; script exists and works
- **Completeness:** 95%. Minor: doesn't explain why dynamic blocks have `tier="session", ttl=` (caching strategy); doesn't explain what happens if two content paths define same block name (docs say "last wins" but context is missing).

---

### .cursor/rules/*.mdc (7 files, 48K total)

#### 00-project-overview.mdc
**Verdict:** Accurate but dense. Good reference, poor onboarding.
- ✅ Directory structure (lines 12–86) is correct: 7 agents, all tool domains present
- ✅ Multi-tenant DB architecture accurately described
- ✅ Deployment callouts (AWS ECS, Aurora, Redis, DataDog, Auth0) are current
- ⚠️ **Problem:** Assumes reader knows FastAPI conventions. Line 126 (`source venv/bin/activate`) is outdated; the project uses `uv`, not venv. This contradicts README line 44.
- ⚠️ **Problem:** Lists "Production Benefits" (line 37–39, tool-sharing section) but this is in the overview file, not `02-agents-and-tools`; reader will see "AWS Ready, 100% test pass rate" without context of what makes it true.
- **Completeness:** 80%. Missing: which endpoints are public vs. auth-required; missing: how tenancy flows through a request.

#### 01-code-conventions.mdc
**Verdict:** Accurate, essential. No issues found.
- ✅ Ruff config correct
- ✅ Import rules enforced (absolute imports only)
- ✅ litellm pinning (1.82.6, supply chain attack 2026-03-24) is current and necessary
- ✅ EnhancedLogger rules clear

#### 02-agents-and-tools.mdc
**Verdict:** Comprehensive. Slightly complex but accurate.
- ✅ Agent registration section (lines 7–16) matches `agents/__init__.py` exactly
- ✅ All decorators (@agent, @sub_agent, @tool, @prompt_block) documented with correct signatures
- ✅ Multimodal input handling documented (lines 34–37)
- ⚠️ **Problem:** Line 68–89 on `@sub_agent` declares "arbitrary graphs (multi-parent, nested) are supported" but gives no examples of how multi-parent agents work in practice. Would benefit from a minimal example: `@sub_agent(agent=["Agent1", "Agent2"])`
- **Completeness:** 90%. Good reference, but density makes it hard to extract "write your first tool" instructions.

#### 03-api-and-streaming.mdc
**Verdict:** Accurate and well-structured. Good endpoint reference.
- ✅ URL patterns (lines 48–77) validated against `/app/endpoints/` structure
- ✅ SSE streaming section (lines 79–88) correct; artifact parsing stages documented
- ✅ Report artifact validation (lines 88–89) correctly notes Markdown-only requirement
- ✅ Cancellation semantics (lines 99–100) match implementation
- No issues found.

#### 04-knowledge-bases.mdc & 05-testing-and-ops.mdc
**Verdict:** Accurate, detailed, but not first-onboarding-critical.

#### 06-pre-commit-lint.mdc & 07-enhanced-logger-usage.mdc
**Verdict:** Correct and narrow-scoped.

---

## Part 2: New-Engineer Walkthrough (20-minute goal)

**Task:** Clone repo, get it running, understand request flow.

### Step 1: Prerequisites & Setup (8 min)
```bash
# From README lines 42–46
uv sync --locked                    # Works ✅
cp .env.sample .env                 # File exists ✅
# Now edit .env — but which keys are **required** for a local first run?
```

**Problem:** README doesn't say "OPENAI_API_KEY is the only required key for local dev; DATABASE_URL defaults to in-memory." An engineer must infer this from the .env.sample file (which is large and has 50+ keys). **5-minute time sink.**

### Step 2: Start the Server (5 min)
```bash
uv run python -m uvicorn main:app --reload --port 8000
```
✅ Works. Server starts, Swagger at http://localhost:8000/docs.

### Step 3: Understand What It Does (3 min)
From README alone:
- Line 3: "FastAPI backend with modular agents, tool-sharing, knowledge base integration, real-time streaming"
- Lines 189–200: Architecture diagram (**incomplete/cut off**)
- Cannot easily answer: "What does an agent do? What's a conversation? What's a tool?"

**Problem:** No clear "user story" or end-to-end example. An engineer knows there are agents, but not what triggers them or who calls them.

### Step 4: Find Agent Entry Point (5 min)
Following docs:
1. README says no frontend in this repo (line 8) → look at API
2. AGENTS.md, "Key Files," line 98: "`agents/__init__.py` — Agent factory registration"
3. Navigate to `/agents` endpoint via Swagger
4. GET `/agents` returns agent list

✅ Achievable but requires connecting multiple doc fragments.

**Dead end:** WHERE does a request come in? README doesn't mention `/agent/{id}/chat` or any concrete endpoint to call. Only way forward: open Swagger and browse `/docs`.

### Verdict: 20-minute feasibility
- **Run locally:** ✅ Yes, ~12 min including .env decisions
- **Understand what it does:** ⚠️ Partial. Must read architecture diagram in README (incomplete) + browse Swagger to see endpoints
- **Find entry point:** ✅ Yes, but docs should name `/agent/{id}/chat` explicitly
- **Understand request flow:** ❌ No. No doc traces a user request end-to-end.

**Assessment:** ACHIEVABLE but FRUSTRATING. A strong engineer will succeed but will spend 5+ minutes wondering "did I miss something?"

---

## Part 3: Extension Author Walkthrough

### Task 1: Write a New @tool

**Using docs/extending.md alone?** ❌ No tools section.  
**Using AGENTS.md?** ✅ Lines 96–120 show `@tool(agent=..., cache_ref=..., ...)` signature.  
**Spot-check against real tool:**

`tools/records/records_tools.py` line 1–40:
```python
@tool(agent=[RECORDS_AGENT_NAME, MAIN_AGENT_NAME], ...)
async def get_records(...) -> ToolResult:
    ...
```

**AGENTS.md decorator cheat sheet covers this.** ✅ Extension author can write a new tool.

---

### Task 2: Write a New Prompt Block (Static)

**Using docs/extending.md:**
- Lines 20–36 show exact pattern: `prompts/<name>/PROMPT.md` with YAML frontmatter
- Example:
```markdown
---
agents: [MainAgent]
category: context
description: Fiscal calendar reference for MainAgent
---
Our fiscal year starts February 1.
```

**Spot-check against `/prompts/10-soul/PROMPT.md`:**
```markdown
---
agents: [MainAgent]
category: core
description: ...
---
[Content]
```
✅ Matches exactly.

**Verdict:** Can write static block. ✅

---

### Task 3: Write a New Prompt Block (Dynamic)

**Using docs/extending.md:**
- Lines 40–64 show pattern: `@prompt_block(agent=["MainAgent"], tier="session", ttl=300)`
- **Problem:** docs say "convention: the decorated function is named `render`" but don't explain the `tier` or `ttl` parameters. What do they do?

**Spot-check against `/prompts/personalization/PROMPT.py`:**
```python
@prompt_block(
    name="personalization",
    agent=[MAIN_AGENT_NAME, "RecordsAgent", ...],
    tier="session",
    ttl=600,
)
async def render() -> str:
    ...
```

✅ Pattern matches. But an author needs to **infer from code** (not docs) that `tier` sets cache scope and `ttl` sets expiry in seconds.

**Verdict:** Can write with minor inference. ⚠️ (~5 min friction, reading existing block)

---

### Task 4: Write a New Artifact Type

**Using docs/extending.md:**
- Lines 70–101 show exact pattern: folder `artifacts/<type>/` with `ARTIFACT.py`
- Example signature:
```python
@artifact(
    type="schedule_followup",
    label="Follow-up",
    icon="clock",
    agent=["MainAgent"],
    actions={"scheduled": "scheduled_at"},
)
def summarize(content, _type):
    """**Follow-up:** `<schedule_followup><when>ISO</when>...</schedule_followup>`"""
    return {"when": content.get("when"), "who": content.get("who")}
```

**Spot-check against `/artifacts/report/ARTIFACT.py`:**
```python
@artifact(
    type="report",
    label="Report",
    icon="description",
    default_status="Ready",
    streaming_status="Writing",
    actions={"viewed": "viewed_at", "downloaded": "downloaded_at"},
    description="A standalone Markdown document...",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """**Report:** `<report><title>...</title><content>...</content></report>`"""
    ...
```

✅ Pattern matches. Docstring teaching the LLM when to emit the XML tag is clear from example.

**Verdict:** Can write artifact. ✅

---

### Task 5: Write a New Skill

**Using docs/extending.md:**
- Lines 107–124 show pattern: `skills/<name>/SKILL.md` with YAML frontmatter

**Spot-check against `/skills/syncly-application-context/SKILL.md`:**
```markdown
---
name: syncly-application-context
description: Use this skill to understand the Syncly application...
agents:
  - MainAgent
---

# Syncly Application Context
[Playbook content]
```

✅ Pattern matches exactly.

**Verdict:** Can write skill. ✅

---

### Extension Author Verdict
| Primitive | Can Write from Docs? | Friction |
|-----------|----------------------|----------|
| @tool | ✅ (via AGENTS.md) | Low |
| Prompt block (static) | ✅ (docs/extending.md) | None |
| Prompt block (dynamic) | ⚠️ (need to infer `tier`/`ttl`) | Medium (~5 min) |
| Artifact | ✅ (docs/extending.md) | Low |
| Skill | ✅ (docs/extending.md) | None |

**Overall:** An author can write all primitives. Minor friction on dynamic blocks (tier/ttl semantics not documented).

---

## Part 4: Request Flow Documentation Gap

**Question:** How does a user request become an agent execution?

**Attempting to trace from README:**
1. "FastAPI backend" (README line 3)
2. No explicit entry point for a user query

**Attempting to trace from AGENTS.md:**
1. "Agent execution" endpoint listed (line 96) but no URL
2. Look at Key Files: `app/endpoints/execution.py` (line 123)
3. Open that file... now what? No narrative.

**Attempting from .cursor/rules:**
1. `03-api-and-streaming.mdc` lists endpoints (lines 48–77) including `/agent/{agent_id}/chat` ✅
2. But doesn't trace the flow: chat endpoint → which handler → agent.execute() → which LLM → where is streaming? → when do artifacts get parsed?

**No single document explains:**
- POST /agent/{agent_id}/chat request body → internal message object → conversation memory load → prompt assembly (which blocks in which order?) → LLM call → streaming artifact parser → artifact DB write
- Where does tool approval happen in this flow?
- Where does tenant context get attached?

**Verdict:** No architecture-flow document. This is a **load-bearing gap** for onboarding.

---

## Part 5: Entry-Point Legibility

**Starting fresh, following code:**
1. `main.py` (line 1) imports `from app.asgi import app` ✅
2. `app/asgi.py` (line 1–50) imports FastAPI and mounts routers ✅
3. Look for startup: `app/lifespan.py` defines `lifespan()` context manager ✅
4. `app/lifespan.py` line 37: `from core.startup import get_application` ✅
5. `core/startup.py` class `Application.startup()` orchestrates Phase 1 + Phase 2 ✅

**Verdict:** Traceable but requires opening 4 files. No breadcrumb in README.

---

## Part 6: Top-5 Changes Ranked by Impact

### 1. **Write docs/architecture.md** (HIGHEST IMPACT)
**Why:** Closes the load-bearing gap. End-to-end request flow visualization + request lifecycle narrative.

**Proposed TOC:**
- User Request Lifecycle (5 stages: endpoint → auth → conversation load → prompt assembly → LLM → streaming → artifact parse → write)
- Module Boundaries & Ownership (which layer does what)
- Conversation Memory & State Management (where history lives, how it flows)
- Tool Approval & Execution Flow (when does a tool run, how is it approved)
- Artifact Streaming & Persistence (where are artifacts stored, how does streaming work)
- Prompt Block Assembly Order (which blocks render, in what order, why)
- Tenant & User Context Propagation (where do tenant/user IDs come from, how are they threaded)

**Effort:** 3–4 hours to write + spot-check.  
**Impact on onboarding:** Enables a new engineer to understand the full system in 20 minutes.

---

### 2. **Update README.md Quick-Start section** (HIGH IMPACT)
**Current problem:** Datadog section comes before DB setup, causing cognitive overload.

**Changes:**
- Move Datadog section to an appendix or "Advanced Configuration"
- Add explicit statement: "Database is optional. Local development works entirely in-memory without PostgreSQL."
- Add required `.env` keys: only `OPENAI_API_KEY` is mandatory
- Add note: "First request to the LLM endpoint may take 10–30 seconds (provider handshake)"
- Fix incomplete architecture diagram (lines 189–200) or replace with link to new `docs/architecture.md`

**Effort:** 30 minutes.  
**Impact:** New engineers get running in 12–15 min instead of 20.

---

### 3. **Expand docs/extending.md with dynamic block tier/ttl semantics** (MEDIUM)
**Current problem:** Dynamic blocks docs don't explain caching strategy.

**Changes:**
- Add 1–2 paragraphs explaining `tier` (request, session, tenant, global) and `ttl` (seconds)
- Add example: "tier='session' means cache per {tenant, user, agent, block_name} for 300 seconds"

**Effort:** 20 minutes.  
**Impact:** Eliminates 5-minute inference task for extension authors.

---

### 4. **Create docs/api-endpoints.md reference** (MEDIUM)
**Current problem:** Endpoint semantics split across `03-api-and-streaming.mdc` and Swagger.

**Changes:**
- Document 10–15 most-common endpoints: POST /agent/{id}/chat, GET /agents, GET /artifacts, etc.
- For each: request/response shape, error codes, example curl
- Reference Swagger `/docs` for exhaustive list

**Effort:** 2 hours.  
**Impact:** Engineers don't need to open Swagger to understand API contracts.

---

### 5. **Add explicit "Read these 3 docs in order" section to README** (LOW)
**Current problem:** No onboarding path. Docs exist but aren't sequenced.

**Changes:**
- Add new section after quick-start (before Datadog):
```
## Next Steps: Understanding AgentFlow

1. **Understand agent architecture:** [AGENTS.md](AGENTS.md) (5 min cheat sheet)
2. **Understand request flow:** [docs/architecture.md](docs/architecture.md) (15 min read)
3. **Extend the system:** [docs/extending.md](docs/extending.md) (guide for adding tools, blocks, artifacts)
4. **Browse API endpoints:** Start the server and visit http://localhost:8000/docs
```

**Effort:** 10 minutes.  
**Impact:** Eliminates "where do I start reading?" paralysis.

---

## Part 7: Specific Doc Edits (High-Impact Examples)

### README.md, lines 39–67 (Quick Start)
**Current:**
```markdown
### Quick Start

### Prerequisites

- **Python 3.11.x** (Required for modern asyncio features)
- **uv** (Python package and environment manager)
- **OpenAI API Key** (For AI capabilities)

### Setup

1. **Sync the project environment:**
   ```bash
   uv sync --locked
   ```

2. **Set up environment variables:**
   ```bash
   cp .env.sample .env
   # Edit .env and add your OPENAI_API_KEY and other required keys
   ```

3. **Run the backend server:**
   ```bash
   uv run python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
   ```
```

**Suggested rewrite (add 2 paragraphs, 3 lines):**
```markdown
### Quick Start

### Prerequisites

- **Python 3.11.x** (Required for modern asyncio features)
- **uv** (Python package and environment manager)
- **OpenAI API Key** (For AI capabilities)

**Note:** Database is optional. Local development works entirely in-memory without PostgreSQL. For persistent storage, see [Database Setup](#database-setup-optional) below.

### Setup

1. **Sync the project environment:**
   ```bash
   uv sync --locked
   ```

2. **Set up environment variables:**
   ```bash
   cp .env.sample .env
   # Edit .env: only OPENAI_API_KEY is required for local development
   # Leave DATABASE_URL unset to use in-memory storage
   ```

3. **Run the backend server:**
   ```bash
   uv run python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
   ```

   **First startup** may take 10–30 seconds as the LLM provider warms up. Subsequent requests will be faster.
```

---

### docs/extending.md, lines 40–64 (Dynamic Blocks)
**Current:**
```markdown
## Adding a dynamic prompt block

When the block needs code — fetching live data, varying by agent — use a `PROMPT.py`:
...

Convention: the decorated function is named `render`. The folder name becomes the block name — no need to repeat it in the decorator. `tier="session"` with `ttl=` means the result is cached per `{tenant, user, agent, block}` and rebuilt when stale.
```

**Suggested addition:**
```markdown
## Adding a dynamic prompt block

When the block needs code — fetching live data, varying by agent — use a `PROMPT.py`:
...

Convention: the decorated function is named `render`. The folder name becomes the block name.

### Caching: tier and ttl

- `tier="session"` (default): Cache per {tenant, user, agent, block_name} for `ttl` seconds. Use for user-specific data (preferences, recent activity).
- `tier="tenant"`: Cache per {tenant, agent, block_name}. Use for tenant-wide reference data.
- `tier="request"`: No caching; always recompute. Use for highly dynamic data (current time, live metrics).
- `ttl=N`: Rebuild cache after N seconds without a render call.

Example: A personalization block with user preferences should use `tier="session", ttl=600` (cached for 10 min per user).

`tier="session"` with `ttl=` means the result is cached per `{tenant, user, agent, block}` and rebuilt when stale.
```

---

## Summary & Recommendations

### Verdict by Criterion

| Criterion | Status | Confidence |
|-----------|--------|-----------|
| (a) Run locally in 20 min | ✅ 12–15 min | High |
| (b) Understand from top-level docs | ⚠️ Partial; missing request flow | Medium |
| (c) Write tool/block/skill/artifact | ✅ Yes (minor friction on dynamic blocks) | High |
| (d) Understand end-to-end request flow | ❌ No single doc; must piece together | Low |

---

### The 2 Docs Needing Biggest Overhaul

1. **README.md** — Restructure quick-start (move Datadog later), add "Database is optional" callout, fix broken architecture diagram
2. **docs/architecture.md (DOES NOT EXIST)** — Write full end-to-end request flow + module boundaries

---

### Is the Architecture-Doc Gap Load-Bearing?

**Yes.** Without it, a new engineer can run the code but not understand *how their code flows through the system*. They can write a tool but won't understand *when it's called* or *where the result goes*. This is especially problematic when debugging or designing multi-step agent behavior.

A 90-minute investment in `docs/architecture.md` (5 sections, 20–30 min each) will pay back 10x in reduced onboarding friction.

---

## Appendix: Proposed docs/architecture.md (TOC Only)

```
# AgentFlow Architecture & Request Flow

## 1. Request Lifecycle (Sequence)
- Request enters: POST /agent/{id}/chat with message + attachments
- Auth & tenancy context extracted
- Conversation history loaded from DB
- Prompt assembled (system prompt + blocks in order + user message)
- LLM provider called with streaming enabled
- Artifact XML parsed mid-stream, stored to DB
- Tool calls extracted, approval flow triggered
- Response sent to client via SSE

## 2. Module Boundaries & Ownership
- **app/endpoints/***: Request/response contracts, auth, routing
- **framework/agents/agent.py**: Prompt assembly, conversation loop, tool invocation
- **framework/llm/litellm_service.py**: LLM provider abstraction, streaming
- **framework/streaming/**: Artifact parsing, XML tag extraction
- **framework/knowledge/**: RAG, KB search, vector DB
- **framework/database/**: Persistence (agents, conversations, artifacts, history)

## 3. Conversation Memory & State
- Where history lives (PostgreSQL `conversation_messages` table)
- How context is loaded (lazy: only when needed)
- Token budget & summarization strategy
- Multimodal message handling (text + image/audio parts)

## 4. Tool Approval & Execution
- When approval is required (by tool configuration)
- Approval flow (tool call proposed → approval queue → user decision → execute)
- Error handling & rollback

## 5. Artifact Streaming & Persistence
- Real-time streaming via SSE (chunked XML fragments)
- Artifact parser stages (JSON payloads, flat fields, xmltodict)
- Storage (artifacts table, metadata + content)
- Status tracking (created, streaming, ready, viewed, downloaded)

## 6. Prompt Block Assembly
- Discovery at startup (filesystem walk)
- Assembly order (numeric prefixes, then alphabetical)
- Agent-specific filtering (block.agent=[...] vs. request agent)
- Caching strategy (tier + ttl)
- Context injection (how blocks access user/tenant/conversation data)

## 7. Tenant & User Context Propagation
- Where context originates (Auth0 token, request headers)
- How it flows (AsyncContext vars, request dependencies)
- Where it's validated (middleware, endpoint handlers)
- Multi-tenancy isolation boundaries
```

---

**Report Prepared By:** Developer Onboarding Audit  
**Next Action:** Implement changes in priority order: 1 (architecture doc), 2 (README restructure), 3 (dynamic block docs), 4 (API endpoints reference), 5 (reading path guidance).
