<div align="center">

<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/brand/hero-mobile.png" />
  <img src="docs/assets/brand/hero.png" width="1200" alt="AgentFlow, built by ES Consulting. Run agents in production. Own the whole stack. The self-hosted, extensible harness for multi-agent AI systems." />
</picture>

<h3>The self-hosted, extensible production harness for multi-agent AI systems.</h3>

<p>
  Multi-agent orchestration · Sandboxed JS &amp; Python execution · Hybrid RAG · Interactive A2MDX artifacts · MCP Client &amp; Server · Agent Lab &amp; Evals · Database-per-tenant isolation
</p>

<p>
  <a href="https://agentflow-docs.esconsulting.io"><img src="https://img.shields.io/badge/Docs-agentflow--docs.esconsulting.io-12492E?style=flat-square&labelColor=0E251B" alt="Documentation" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%20%7C%203.12-12492E?style=flat-square&labelColor=0E251B&logo=python&logoColor=CCF664" alt="Python 3.11 | 3.12" />
  <img src="https://img.shields.io/badge/FastAPI-Async%20SSE-12492E?style=flat-square&labelColor=0E251B&logo=fastapi&logoColor=CCF664" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-pgvector-12492E?style=flat-square&labelColor=0E251B&logo=postgresql&logoColor=CCF664" alt="PostgreSQL pgvector" />
  <img src="https://img.shields.io/badge/Redis-Required-12492E?style=flat-square&labelColor=0E251B&logo=redis&logoColor=CCF664" alt="Redis" />
  <img src="https://img.shields.io/badge/Web%20App-Vue%203-12492E?style=flat-square&labelColor=0E251B&logo=vuedotjs&logoColor=CCF664" alt="Vue 3 Web App" />
  <img src="https://img.shields.io/badge/MCP-Client%20%26%20Server-12492E?style=flat-square&labelColor=0E251B" alt="MCP Client and Server" />
</p>

<p>
  <a href="https://agentflow-docs.esconsulting.io"><strong>Documentation</strong></a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#platform-capabilities">Capabilities</a> ·
  <a href="#what-you-can-build">Use Cases</a> ·
  <a href="#built-to-be-extended">Extensibility</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#clients-sdks-and-cli">Clients &amp; SDKs</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

</div>

---

## What is AgentFlow?

Building an AI prototype takes an afternoon. Running multi-agent AI reliably in production takes months of infrastructure: tenant isolation, streaming recovery across disconnects, human-in-the-loop approvals, sandboxed code execution, hybrid document retrieval, durable long-running goals, cost ledgers, guardrails, evaluations, and OAuth integrations.

**AgentFlow** gives you that entire production harness as a self-hosted, cleanly layered system that you deploy in your own cloud and own outright. It ships as a FastAPI backend, an optional standalone Vue 3 web app (`web/`), generated Python and TypeScript SDKs, a standalone CLI, and a versioned **Extension API** so you build domain-specific products on top of Core without forking it.

- **Own your stack:** Deploy on AWS, GCP, Azure, or local Docker with PostgreSQL (`pgvector`), Redis, and S3-compatible storage. No vendor lock-in.
- **Built like a team, not a single prompt:** Coordinate a root agent with isolated specialist sub-agents, each with its own prompt blocks, model settings, knowledge bases, tools, skills, artifacts, and guardrails.
- **Production controls out of the box:** Database-per-tenant isolation, provider-neutral OIDC/JWKS and static JWT auth, fail-closed Redis budgets, exact-decimal spend ledgers, cooperative cancellation, and replayable SSE event streams.
- **Designed for humans and AI agents:** Clean OpenAPI contract (`contracts/openapi/agentflow.openapi.json`), Mintlify docs with `llms.txt`, and strict public boundaries.

---

## Architecture

Every request flows through a single, auditable pipeline from client surfaces to isolated tenant storage:

<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/diagrams/architecture-mobile.png" />
  <img src="docs/assets/diagrams/architecture.png" width="1200" alt="AgentFlow architecture in five layers. Clients (web app, SDKs and CLI, Slack and Teams, MCP clients) call the API and identity layer, which authenticates the caller and resolves the tenant and scope. The agent runtime then runs the turn with its orchestrator, context, safety and Agent Lab. It uses capabilities: models, sandboxes, hybrid RAG and outputs. Tenant data lives in PostgreSQL, Redis and S3 storage, which the runtime also reads and writes directly." />
</picture>

> Read the full visual architecture in [`docs/architecture.mdx`](docs/architecture.mdx) or trace every source module end to end in [`docs/architecture.md`](docs/architecture.md).

---

## Platform Capabilities

| Layer | What AgentFlow Ships Out of the Box |
|---|---|
| **Multi-Agent Orchestration** | Root agent + specialist sub-agents (`MainAgent`, `DefaultSubAgent`, `ResearchAgent`, `SlackAgent`, `ResourceAuthorAgent`, `EvalImproverAgent`, `EvaluationJudgeAgent`, `ModelCouncilAgent`) with strict capability boundaries, synchronous or background delegation, and single-owner root turns. |
| **Sandboxed Code Execution** | **SugarBun** JS/TS runtime for custom tenant tools and toolkits (JSDoc schema parsing, worker pooling, 10-host FQDN network allowlist) plus **Pyodide (Python 3.14 wasm32)** for `execute_code` / `python_stats` with vendored `numpy` + `pandas` and zero network/write access. |
| **Rich Interactive Artifacts** | 27+ built-in artifact types (reports, magazines, formula-driven IronCalc spreadsheets, 8+ chart types, layered maps, static & animated HTML canvases, two-host xAI audio podcasts, draft plans) plus **A2MDX** custom artifacts (60 declarative components), button actions, and live view controls (`interact_artifact`). |
| **Knowledge Bases, Vision & Citations** | Database-per-tenant `pgvector` hybrid search (semantic + keyword + reranking + contextual enrichment) across PDF, DOCX, PPTX, XLSX, HTML, images, and website crawls. Automatic PPTX slide rendering and ranking, `view_file` zoom inspection, and unified citations across KBs, web, attachments, and wiki. |
| **Memory, Wiki & Context Hygiene** | Core & archival memory with pre-turn auto-recall and sleep-time curation; per-user Personal Markdown Wiki with 30-day version/trash retention and sleep-time curation; cache-aware batched tool-result eviction (**Hydration Retention**); summary & provider-native compaction; 10-category context inspection. |
| **Models, Council & Decisions** | 84 catalog models across 6 providers (Anthropic, OpenAI, Gemini, Bedrock, OpenRouter, xAI), native adapters + OpenAI Responses API, reasoning effort/budget controls, BYO encrypted keys, **Model Council** (multi-LLM debate, 23 personas, voting & rapporteur synthesis), and **Native Decision Models** (calibrated probability/rubric batches up to 1,000 items). |
| **Goals, Async & Streaming** | Conversation-level **Goals** with evidence-backed criteria, working journal, and durable wait primitives (`delay`, `wait_until`, `wait_for_any`, `wait_for_artifact_response`); background sub-agent delegation events (`wait_for_event`); replayable Redis SSE event journal (`Last-Event-ID`); async webhook completion callbacks. |
| **MCP Client & Agent-as-MCP-Server** | **Consume** external MCP servers via curated catalog, probe, selective tool import, OAuth 2.1 + PKCE, and MCP resources. **Expose** any AgentFlow agent as a standards-compliant Streamable HTTP MCP server (`/mcp/x/{public_id}`) with built-in OAuth 2.1 Authorization Server and Claude Code / Claude Desktop setup snippets. |
| **Integrations & Channels** | Personal OAuth 2.0 connected accounts (**GitHub**, **Google Drive**, **Notion**), 12 built-in workspace integrations, tenant-defined **Custom HTTP API** integrations, multi-bot **Slack** (webhooks, Socket Mode, automated app provisioning, OIDC user self-linking), and **Microsoft Teams** bots. |
| **Agent Lab & Product Evals** | Side-by-side multi-candidate experimentation, repeated trials (1–5x), AI-assisted recommendations, durable product evaluation runs with frozen tool mocks, blinded versioned judge (`EvaluationJudgeAgent`), Hoeffding 95% intervals, human judge calibration (Cohen's kappa), CLI runners, and a zero-provider CI safety gate. |
| **Governance, Security & Ops** | Human-in-the-loop approvals (including durable background & bulk approvals), blocking/background LLM guardrails (`pii_detection`, `adherence_detection`, `roost_open_safety`), exact-`NUMERIC` spend ledger, fail-closed Redis budgets, hierarchical scopes, chat-only members, definition versioning & export/import portability, and vendor-neutral observability. |

---

## What You Can Build

AgentFlow is a general-purpose harness designed to power radically different products from one codebase. See [`docs/use-cases.mdx`](docs/use-cases.mdx) for complete architecture blueprints.

| Use Case | Key AgentFlow Primitives Combined |
|---|---|
| **Deep Research & Synthesis Analyst** | `ResearchAgent` · Web search & URL context · Hybrid RAG KBs · Unified citations · Reports & two-host audio podcasts |
| **White-Label Multi-Tenant SaaS Assistant** | Database-per-tenant isolation · Hierarchical scopes · Runtime session exchange · Custom A2MDX artifacts · Chat-only members |
| **Enterprise Slack & Teams Knowledge Copilot** | Multi-bot Slack & Microsoft Teams · OIDC user self-linking · Personal Wiki & Memory · Human approvals · Bot budgets |
| **Autonomous Long-Running Workflows** | Conversation Goals with evidence-backed criteria · `delay` / `wait_until` / `wait_for_any` · Background delegation events · Webhook callbacks |
| **Sandboxed Data & Analytics Workbench** | JavaScript and Python `execute_code` (`numpy`/`pandas`) · IronCalc formula spreadsheets · Interactive charts & maps · SugarBun custom JS tools |
| **Continuous Agent Quality Engineering** | Agent Lab side-by-side comparisons · Repeated trials · Durable eval runs · Human judge calibration · Deterministic CI safety gate |
| **Vertical Domain Platform** | `AgentFlowExtension` (`AgentFlowAPI`) · Isolated extension Postgres schemas · Scoped settings & secrets · Bundled content packs |

---

## Built to Be Extended

Build your product's agents, tools, prompts, skills, artifacts, scopes, routes, and settings in an **extension** — a standard Python package loaded explicitly via `AGENTFLOW_EXTENSION_MODULES`. Fork Core only to contribute to the framework itself.

```python
from agentflow_core.extensions import AgentFlowAPI, AgentFlowExtension
from agentflow_core.extensions.api.agents import MAIN_AGENT_NAME, SubAgent, sub_agent
from agentflow_core.extensions.api.tools import tool


@tool(name="pick_greeting", description="Return a localized greeting for a visitor.")
async def pick_greeting(name: str, locale: str = "en") -> str:
    greetings = {"en": "Hello", "es": "Hola", "fr": "Bonjour"}
    return f"{greetings.get(locale, 'Hello')}, {name}!"


@sub_agent(
    name="HelloAgent",
    description="Greets visitors in their preferred language.",
    icon="chat",
    parents=[MAIN_AGENT_NAME],
)
class HelloAgent(SubAgent):
    pass


def setup(af: AgentFlowAPI) -> None:
    af.agents.add("HelloAgent", HelloAgent, tools=("pick_greeting",))


extension = AgentFlowExtension(
    id="hello-extension",
    version="0.1.0",
    setup=setup,
)
```

`AgentFlowAPI` exposes **14 versioned registration namespaces** (`af.agents`, `af.tools`, `af.routes`, `af.auth`, `af.scopes`, `af.settings`, `af.mentions`, `af.integrations`, `af.policies`, `af.budgets`, `af.lifecycle`, `af.events`, `af.evals`, `af.slack`), isolated per-extension PostgreSQL schemas with a public-DDL guard, packaged `VIEW.a2mdx` artifact views, and a **database-free test kit**:

```bash
# Validate an extension offline with zero database or network setup
python -m agentflow_core.bootstrap.check_extensions
python -m agentflow_core.extensions.check_imports my_extension
```

- Start with the runnable [**Hello extension**](examples/hello_extension/) and the hierarchical [**Northwind (Region → Plant) extension**](examples/northwind_extension/).
- Read the [Extending AgentFlow guide](docs/guides/extending-agentflow.mdx) ([Write an extension by hand](docs/guides/extensions/first-extension.mdx) is the CI-tested bash walkthrough) and the [extension reference](docs/guides/extensions/descriptor.mdx).

---

## Quick Start

Choose the fastest path for your machine.

### Option 1: One-Command Full Stack (API + Vue Web App)

`make up` boots the FastAPI backend, the Vue 3 web app, isolated PostgreSQL (`pgvector`), Redis, and S3-compatible file storage containers with no sign-in, tenant switching, or cloud accounts required.

**Prerequisites:** Docker with Compose v2, Python 3.11 or 3.12, [`uv`](https://docs.astral.sh/uv/) 0.13.x, Node `>=22.23.4 <25`, and pnpm (`corepack enable pnpm`). The web app installs only public npm packages, so no registry token is needed.

```bash
make up
```

Open **`http://127.0.0.1:5173`** (API runs at `http://127.0.0.1:8001`). On first start, an ignored `.env.local` is created with a persistent encryption key — add one provider key (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENROUTER_API_KEY`) and restart, or configure a provider on the web app's **Model Access** page.

- **API only (no Node or pnpm required):** run `make local` instead.
- **Stop containers while keeping local data:** press `Ctrl-C`, then run `make local-stop`.
- **Isolated ports:** storage binds to loopback ports `15432`, `16379`, and `14566` (override via `AGENTFLOW_LOCAL_*_PORT` in `.env.local`). Never use this unauthenticated local mode as a hosted deployment.

#### Name your local workspace

Run `make up TENANT=blue-lab` to start one local tenant named `blue-lab`. Use 1–63 lowercase letters, digits, hyphens or underscores, starting with a letter or digit. Reserved database names are rejected. The same option works with `make local` for the API alone.

Each name gets separate Docker volumes for PostgreSQL, Redis and local file storage. Changing names creates or reopens a workspace without renaming the old one. The checkout still shares its ports, encryption key and any provider keys in `.env.local`. Press Ctrl-C and run `make local-stop TENANT=blue-lab` before switching. Restart with the same name to see your saved data.

The default is `agentflow`. To keep a different default, set `AGENTFLOW_LOCAL_TENANT=blue-lab` in `.env.local`. An explicit `TENANT=` argument takes precedence. This does not create hosted tenants or enable a tenant switcher.

### Option 2: Docker Compose Quick Start (Backend Stack)

Requirements: Python 3.11 or 3.12, Docker, an API key for one LLM provider, and [`uv`](https://docs.astral.sh/uv/) 0.13.x (`uv self update 0.13.4` to match CI and Docker).

```bash
uv sync --locked
cp .env.sample .env
```

Uncomment the **Minimal local setup** block at the top of `.env`: set `OPENAI_API_KEY` (or another provider key) and keep the Docker values for `DATABASE_URL`, `DEV_AUTH_BYPASS=true`, and `DEV_TENANT_NAME=agentflow`. Migrate first — the API refuses to start against an unmigrated tenant database:

```bash
make db-migrate-docker          # starts PostgreSQL, runs Alembic migrations + system catalog sync
make dev-db                     # API on http://localhost:8001, PostgreSQL and Redis in Docker
make health                     # liveness check
curl http://localhost:8001/ready # 200 once the tenant database is migrated and bootstrapped
```

Run `make doctor` to diagnose setup issues, or `make help` to list every target.

### Send Your First Chat

With `DEV_AUTH_BYPASS=true`, requests without an `Authorization: Bearer` header run as `dev|local-dev-user` in `DEV_TENANT_NAME` (sending any `Authorization: Bearer` header disables the bypass and verifies the token normally). Agent IDs are per-tenant UUIDs, so look up the built-in `MainAgent` first:

```bash
BASE=http://localhost:8001
AGENT_ID=$(curl -s "$BASE/api/v1/agents" | jq -r '.[] | select(.name == "MainAgent") | .id')

curl -N -X POST "$BASE/api/v1/agents/$AGENT_ID/chat" \
  -H 'Content-Type: application/json' \
  -d '{"message": "Say hello in five words.", "message_id": "first-chat-1"}'
```

`message` and `message_id` are the only required fields. The response streams as Server-Sent Events (`id:` + JSON `data:`):

| Event `type` | Meaning |
|---|---|
| `stream_accepted` | Returns `content.conversation_id` and `content.recovery_stream` to resume after any disconnect. |
| `stream_run_started` | The run passed admission and started executing. |
| `delta` (`type: "tool_progress"`) | Live preparation and tool execution progress updates. |
| `start` | The agent began its turn. |
| `delta` (string `content`) | Streamed answer text, chunk by chunk. |
| `end` | Final `content.result`, `content.success`, token counts, models used, and cost. |

Example `end` event (abridged):

```json
{"type": "end", "content": {"result": "Hello! How can I help?", "success": true, "llm_calls": 1, "models_used": ["openai/gpt-5.4-nano"]}}
```

Pass the `conversation_id` from `stream_accepted` with a new `message_id` to continue the conversation. Interactive OpenAPI schemas are served at **`$BASE/docs`**.

<details>
<summary><strong>More local setups: Host Uvicorn · Extensions · Health-only mode · S3 storage · Attachment limits</strong></summary>

#### Running directly on the host

Point `.env` at local PostgreSQL and Redis (`DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow`, `REDIS_URL=redis://localhost:6379/0`), set `ENCRYPTION_KEY` (`openssl rand -hex 32`), then run:

```bash
make db-migrate
uv run python -m uvicorn agentflow_core.main:app --reload --port 8000 --log-config agentflow_core/config/uvicorn_logging.json
```

Redis is required: budget admission is fail-closed, so outbound LLM calls return `503` until `REDIS_URL` is reachable. `make db-setup` initializes a local PostgreSQL database with `pgvector` without Docker.

#### Developing an extension with `make up` / `make local`

Neither command inherits `AGENTFLOW_EXTENSION_MODULES` or `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED` from your shell. Opt in via `.env.local` and restart:

```bash
# .env.local (PYTHONPATH is relative to this checkout)
PYTHONPATH=examples/hello_extension
AGENTFLOW_EXTENSION_MODULES=hello_extension.extension
# Optional: also load bundled packs under content_packs/
AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=true
```

Inspect everything registered on an agent:

```bash
uv run python agentflow_core/scripts/inspect_agent.py MainAgent
# or: GET /api/v1/agents/{agent_id}/manifest
```

#### Dev bypass tenant/user overrides

Under `DEV_AUTH_BYPASS=true` with `LOCAL_DEVELOPMENT=true`, `x-agentflow-tenant` and `x-agentflow-user-id` select a different tenant database and user ID for a single request (`snc-tenant` / `snc-userid` are also accepted; sending conflicting values returns `400`). Only the default `dev|local-dev-user` subject administers shared agent resources; overriding `x-agentflow-user-id` treats the caller as an ordinary member.

#### Health/docs-only mode (no database)

```bash
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn agentflow_core.main:app --port 8000 --log-config agentflow_core/config/uvicorn_logging.json
curl http://localhost:8000/health   # 200 {"status": "healthy"}
curl http://localhost:8000/ready    # 503 {"ready": false, "reason": "database not configured"}
open http://localhost:8000/docs
```

#### S3 storage for uploads

`make up` and `make local` start their own file storage and create its bucket, so uploads need no setup. To use another S3 endpoint with them, set `S3_ENDPOINT_URL` and its credentials in `.env.local`.

The other setups can use LocalStack. It keeps files only while it runs. Bucket names contain `ENVIRONMENT`, so set it to the value your API uses:

```bash
make local-s3-start
export S3_ENDPOINT_URL=http://localhost:4566 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_REGION=us-east-1
ENVIRONMENT=development make s3-create-bucket TENANT=agentflow S3_ENDPOINT_URL="$S3_ENDPOINT_URL" PYTHON_BIN=.venv/bin/python
```

Use `http://localstack:4566` when the API runs in Docker Compose, and restart the API after changing the endpoint.

#### Attachment upload limits

Chat attachments accept up to **100 MiB (104,857,600 bytes) per file** and **25 files per message** (`GET /api/v1/attachments/policy` is the authoritative client contract). Keep `AGENTFLOW_MAX_REQUEST_BODY_BYTES` (default 104 MiB) and upstream proxy limits above the per-file cap for multipart overhead. Inline text is bounded at 50,000 tokens per file (with paginated `read_attachment` access to the full source); image vision processing has a separate 20 MiB limit.

</details>

---

## Clients, SDKs, and CLI

All clients talk to AgentFlow Core over HTTP + Server-Sent Events and stay strictly synchronized with the canonical OpenAPI contract (`contracts/openapi/agentflow.openapi.json`).

| Surface | Path | Description |
|---|---|---|
| **Web App** | [`web/`](web/README.md) | Standalone Vue 3 + Acorn UI workspace: Chat, Agent Lab, Evaluations, Topic Analytics, Configuration, Context Hub, Cloudflare Worker & Docker deploy. Backend installs and deploys cleanly without it. |
| **Python SDK** | [`packages/sdk-python/`](packages/sdk-python/README.md) | Generated sync & async `Client` / `AsyncClient` (`httpx2` + `pydantic` v2), `RefreshingBearer`, and typed SSE streaming. |
| **TypeScript SDK** | [`packages/sdk-ts/`](packages/sdk-ts/README.md) | `@es-agentflow/sdk` — generated operations, typed SSE streams, OIDC/M2M/dev auth strategies, and automatic 401 retry. |
| **CLI** | [`packages/cli/`](packages/cli/README.md) | `@es-agentflow/cli` — profiles (`~/.agentflow/credentials.toml`), OIDC device/M2M/bearer/dev login, agents, tools, conversations, approvals, and interactive streaming `chat` REPL. |

```bash
make cli-setup       # Set up local JS workspace (CLI + TS SDK)
make sdk-gen         # Regenerate OpenAPI spec, docs/openapi.json, Python SDK, and TS SDK
make cli-pack-test   # Test CLI and TS SDK as installed packages
make release-npm     # Publish TS SDK and CLI under the public npm `core` tag (post-merge)
```

---

## Repository Structure

```text
agentflow/
├── main.py                  # Uvicorn ASGI entrypoint shim
├── app/                     # FastAPI app, auth/scope middleware, HTTP endpoints, Agent MCP server
├── framework/               # Core engine (agents, tools, sandboxes, prompts, LLM, RAG, goals, memory, wiki, evals, extensions)
├── agents/                  # Built-in system agents (MainAgent, ResearchAgent, SlackAgent, ResourceAuthorAgent, EvalImproverAgent, ...)
├── tools/                   # Built-in tool implementations grouped by domain
├── artifacts/               # 27+ built-in artifact types + A2MDX contract
├── skills/                  # Built-in operational playbooks (SKILL.md)
├── connection_providers/    # Personal OAuth 2.0 providers (GitHub, Google Drive, Notion)
├── sandbox/                 # SugarBun JS/TS runtime config + vendored Pyodide Python 3.14 wasm32 assets
├── agentflow_core/migrations/              # Alembic database-per-tenant migrations
├── eval_datasets/           # Built-in evaluation datasets and fixtures
├── eval_environments/       # Built-in evaluation environments (demo, generic, tool_selection)
├── examples/                # Runnable extensions (hello_extension, northwind_extension)
├── packages/                # Generated Python (`sdk-python`) and TypeScript (`sdk-ts`) SDKs, the `@es-agentflow/cli`
│                            # CLI (`cli`), and the npm workspace that links them
├── web/                     # Optional standalone Vue 3 web application (isolated pnpm project)
└── docs/                    # Unified documentation home (Mintlify `.mdx` site + internal engineering `.md` docs)
```

### Common Development Commands

```bash
# Format, lint & type check
uv run ruff check . --fix && uv run ruff format .
uv run pyright

# Tests (see tests/README.md)
make test-changed            # Fast pre-push test run for changed files
make test-quick
make test-unit-parallel
uv run pytest tests/integration tests/security -m "not real_api and not live" --no-cov

# Migrations (Alembic)
make db-migrate                           # Migrate database in DATABASE_URL
uv run python agentflow_core/scripts/migrate_tenants.py  # Migrate all configured tenant databases
uv run python -m scripts.alembic_cli heads                      # Check for migration head conflicts

# Dependencies (pinned to uv 0.13.4)
uv lock --check

# Preview documentation locally (http://localhost:3000)
cd docs && npx mintlify dev
```

---

## Documentation

All documentation lives in a single unified directory: **[`docs/`](docs/README.md)** (published at **[agentflow-docs.esconsulting.io](https://agentflow-docs.esconsulting.io)**).

| Guide | What You Will Find |
|---|---|
| [**Introduction**](docs/introduction.mdx) | First-principles overview of AgentFlow — start here with zero prior context. |
| [**Quickstart**](docs/quickstart.mdx) | Full-stack local launch, Docker Compose, REST, SDKs, and CLI. |
| [**Use Cases**](docs/use-cases.mdx) | Seven real-world reference architectures built on AgentFlow Core. |
| [**Using Docs with AI Agents**](docs/ai-agents-guide.mdx) | `llms.txt`, `.md` mirrors, OpenAPI & Extension API contracts for coding agents. |
| [**Extending AgentFlow**](docs/guides/extending-agentflow.mdx) | Building extensions with `setup(af)` and extension API v2 with isolated schemas and offline testing. |
| [**Agent Lab & Evaluations**](docs/guides/evaluations.mdx) | Multi-candidate testing, blinded LLM judging, human calibration, and CI gates. |
| [**Deployment & Operations**](docs/guides/deployment.mdx) | Process roles, connection budgets, Redis, observability, table retention, and troubleshooting. |
| [**Engineering & Internals Index**](docs/README.md) | Deep request traces, ADRs, generated config & retention tables, and rules engine docs. |

---

## Contributing & Security

- **[`CONTRIBUTING.md`](CONTRIBUTING.md):** Development setup, required checks, migration rules, and pull request expectations.
- **[`AGENTS.md`](AGENTS.md):** Repository conventions and contracts for coding agents and contributors (`CLAUDE.md` imports it).
- **[`SECURITY.md`](.github/SECURITY.md):** Responsible vulnerability disclosure process.

---

## License

AgentFlow is licensed under the [Apache License 2.0](LICENSE). You can use, change and redistribute it, including in
commercial products. Bundled third-party material keeps its own license; [`NOTICE`](NOTICE) lists it.

---

<div align="center">
  <p>Built by <a href="https://esconsulting.io"><strong>ES Consulting</strong></a></p>
</div>
