# AgentFlow Backend

A powerful, production-ready AI agent framework backend built with FastAPI. Features modular agent architecture, tool sharing, streaming responses, and knowledge base integration.

## 🎯 **Key Features**

- **🤖 Modular AI Agent Framework**: Easily create and deploy custom AI agents with specialized capabilities
- **🛠️ Advanced Tool Sharing System**: Global tool registry with automatic deduplication and shared instances across agents
- **🔄 Automatic Agent Discovery**: Sub-agents auto-register using decorators without manual configuration
- **⚡ Real-time Streaming**: Advanced chunk streaming via Server-Sent Events (SSE)
- **⛔ Execution Cancellation**: Cancel any running agent execution with cooperative cancellation system
- **📊 Knowledge Base Integration**: Built-in knowledge base system with semantic search and AI-powered document processing
- **🧠 Enhanced Memory Management**: Smart conversation memory with token-based limits, summarization, and context preservation
- **🎨 Modern UI**: Clean Vue.js frontend with real-time timeline visualization
- **🔧 Production-Grade Architecture**: Clean separation of concerns with comprehensive error handling and zero-duplicate tool instances
- **📝 Structured Logging**: Centralized logging with automatic context injection

## 🏗️ **Tool Sharing Architecture**

AgentFlow features a sophisticated tool sharing system that eliminates duplication and provides optimal memory efficiency:

### **Global Tool Registry**
- **Shared Instances**: Tools with the same name share identical UUID across all agents
- **Memory Efficient**: Single tool instance used by multiple agents instead of creating duplicates
- **Clean Logging**: No more "Skipping duplicate tool" messages in production
- **Thread-Safe**: All registry operations are thread-safe with proper locking

### **Automatic Discovery**
- **Decorator-Based**: Tools use `@tool` decorator for automatic registration
- **Agent Targeting**: Tools can target specific agents using `agent="AgentName"` parameter
- **Sub-Agent Auto-Registration**: `@sub_agent` decorator automatically registers agents with their masters
- **Zero Configuration**: No manual `__init__.py` updates required

### **Production Benefits**
- **AWS Ready**: Tested and verified for production deployment
- **Test Reliable**: 100% test pass rate with proper isolation
- **Performance Optimized**: Shared memory usage and reduced overhead
- **Developer Friendly**: Automatic discovery eliminates boilerplate

## 🚀 Quick Start

### Prerequisites

- **Python 3.11.x** (Required for modern asyncio features)
- **uv** (Python package and environment manager)
- **OpenAI API Key** (For AI capabilities)

### Setup

1. **Create and activate virtual environment:**
   ```bash
   uv venv --python 3.11
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   ```

2. **Install dependencies:**
   ```bash
   uv pip sync requirements.lock
   ```

3. **Set up environment variables:**
   ```bash
   cp .env.sample .env
   # Edit .env and add your OPENAI_API_KEY and other required keys
   ```

4. **Run the backend server:**
   ```bash
   python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
   ```

**Backend runs on** `http://localhost:8000`

**API Documentation:** `http://localhost:8000/docs`

### Refresh lockfiles

When changing `requirements.txt` or `requirements-dev.txt`, regenerate lockfiles:

```bash
uv pip compile requirements.txt -o requirements.lock --python-version 3.11 --generate-hashes --quiet
uv pip compile requirements-dev.txt -c requirements.lock -o requirements-dev.lock --python-version 3.11 --generate-hashes --quiet
```

CI and Docker pin `uv==0.11.3`; keep local `uv` on the same version to avoid lockfile drift.
## Datadog LLM Observability

AgentFlow already runs with `ddtrace-run` in Docker and has baseline APM wiring. To get useful LLM Observability data, treat the implementation as six explicit steps:

1. Enable the runtime flags.
   - Set `DD_TRACE_ENABLED=true`.
   - Set `DD_LLMOBS_ENABLED=true`.
   - Set `DD_LLMOBS_ML_APP` to a lowercase application name, usually `agentflow`.
   - If you use Datadog Agentless submission, also set `DD_SITE` and `DD_API_KEY`.
2. Raise the Datadog client floor.
   - Keep `ddtrace` at `>=3.17.0` so the Python SDK supports `LLMObs.annotation_context()`, prompt tracking, session tags, and the Responses API features this repo relies on.
3. Instrument the primary LLM path.
   - `framework/llm/litellm_service.py` should emit an LLM span around the `litellm.aresponses()` path.
   - Annotate `input_data`, `output_data`, and `metrics` so Datadog can derive token/cost dashboards.
   - Capture `time_to_first_token` for streamed calls and total cost when the provider exposes it.
4. Instrument tool execution.
   - `framework/agents/tool_executor.py` should emit per-tool spans with sanitized inputs and outputs.
   - Keep approval payloads, raw args, and tool results redacted or summarized if they may contain sensitive data.
5. Attach session and user context.
   - Root spans should include conversation/session identifiers plus user and tenant tags from `ExecutionContext` and request context.
   - This is what makes LLM traces searchable per user and per conversation.
6. Track prompt versions.
   - Use `LLMObs.annotation_context(prompt=...)` immediately before the provider call.
   - Include stable prompt IDs and versions so prompt changes are visible in Datadog over time.

Recommended code touchpoints for the implementation work:

- `framework/observability/llmobs.py`
- `framework/llm/litellm_service.py`
- `framework/agents/tool_executor.py`
- `framework/models/executable.py`
- `app/endpoints/execution.py`
- `app/endpoints/llm.py`
- `framework/agents/_prompt_mixin.py`

The practical outcome should be:

- One root workflow/agent trace per user request.
- One LLM span per model call with token, cost, and TTFT metrics.
- One tool span per tool call with safe input/output capture.
- Prompt metadata that allows version-by-version comparison in Datadog.

## 🗄️ **Database Setup (Optional)**

AgentFlow supports PostgreSQL with PGVector for persistent storage of agents, conversations, and execution history. Database persistence is **optional** - the application works perfectly without it using in-memory storage.

### Quick Setup

```bash
# Automated setup (recommended)
make db-setup

# Or run the script directly
./scripts/local-postgres-setup.sh
```

This will:
- Check PostgreSQL installation
- Create the `agentflow` database
- Enable PGVector extension
- Run database migrations
- Update your `.env` file
- Verify the setup

### Manual Setup

```bash
# 1. Install PostgreSQL with PGVector
brew install postgresql@15 pgvector  # macOS
# OR
sudo apt-get install postgresql-15 postgresql-15-pgvector  # Linux

# 2. Create database and enable extension
createdb agentflow
psql agentflow -c "CREATE EXTENSION IF NOT EXISTS vector;"

# 3. Set environment variable in .env
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow

# 4. Run migrations
python scripts/db_migrate.py

# 5. Verify setup
python scripts/check_database.py
```

### Database Commands

```bash
make db-setup      # Set up local database
make db-migrate    # Run migrations
make db-check      # Verify database health
make db-reset      # Reset database (WARNING: deletes all data)
make db-shell      # Open PostgreSQL shell
```

### Docker Setup

```bash
# Start with database
docker-compose --profile database up -d

# Or use makefile
make dev-db  # Development with database
```

**Documentation:**
- **Complete Setup Guide**: `docs/POSTGRES_DEPLOYMENT.md`
- **Migration Conflicts**: `docs/MIGRATION_CONFLICTS.md` (multi-developer teams)
- **Existing Install Migration**: `docs/MIGRATING_TO_POSTGRES.md`
- **Production Checklist**: `docs/PRODUCTION_MIGRATION_CHECKLIST.md`

## 🏗️ **Architecture Overview**

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           AgentFlow Backend (FastAPI)                          │
├─────────────────────────────────────────────────────────────────────────────────┤
│  Agent Framework          │  Tool System              │  Knowledge Base API     │
│  ├── Master Agent         │  ├── Tool Registry        │  ├── Document Processing │
│  ├── Sub-Agents           │  ├── Tool Sharing         │  ├── Vector Storage     │
│  └── Agent Registry       │  └── Tool Discovery       │  └── Semantic Search   │
│                           │                           │                         │
│  Streaming Engine         │  LLM Integration          │  API Endpoints          │
│  ├── SSE Support          │  ├── OpenAI Support       │  ├── Agent Management  │
│  ├── Real-time Events     │  ├── Multi-Provider       │  ├── Tool Execution    │
│  └── Progress Tracking    │  └── Retry Logic          │  └── Knowledge Bases   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

## 🧠 **Enhanced Memory Management**

AgentFlow features a sophisticated memory management system that intelligently handles conversation history:

- **🧠 Message-Based Pruning**: Keeps system context and the most recent conversation turns for LLM calls
- **📝 Optional LLM Summarization**: Can summarize older messages into a single system message (requires an LLM service)
- **🔄 Recent-Turn Preservation**: Preserves a configurable number of recent user turns (plus a minimum message floor)
- **⚡ Async Support**: Modern async/await patterns for memory operations

**Usage Examples:**
```python
# Basic usage
memory_manager = ConversationMemoryManager()
pruned_messages = await memory_manager.manage_conversation_history(messages)

# Custom configuration (summarization requires llm_service)
config = MemoryConfig(
    max_conversation_messages=50,
    target_conversation_messages=30,
    preserve_recent_turns=10,
    enable_summarization=True
)
memory_manager = ConversationMemoryManager(config=config, llm_service=llm_service)
pruned_messages = await memory_manager.manage_conversation_history(messages)
```

## 📁 **Project Structure**

```
agentflow/ (Backend)
├── README.md                    # This file
├── CLAUDE.md                   # LLM context guide for AI assistants
├── main.py                     # FastAPI application entry point (1200+ lines)
├── requirements.txt            # Python dependencies
├── requirements-dev.txt        # Development dependencies
├── requirements.lock           # Locked dependencies for reproducible builds
├── requirements-dev.lock       # Locked development dependencies
├── pyproject.toml              # Python project & tool configuration
├── .env.sample                 # Environment variables template
├── Dockerfile                  # Production Docker configuration
├── docker-compose.yml          # Multi-service Docker setup
├── Makefile                    # Development automation commands
│
├── framework/                  # Core agent framework
│   ├── agents/                 # Agent implementations
│   │   ├── agent.py            # Main Agent class (2600+ lines - needs refactoring)
│   │   └── conversation_memory.py # Memory management
│   ├── knowledge/              # Knowledge base system (26 components)
│   │   ├── knowledge_base.py   # Main knowledge base class
│   │   ├── embedders/          # Text embedding implementations
│   │   ├── rerankers/          # Result reranking
│   │   ├── sources/            # Document processors
│   │   └── vectordb/           # Vector database backends
│   ├── tools/                  # Tool system
│   │   ├── tool_manager.py     # Tool registry and management
│   │   └── decorators.py       # Tool registration decorators
│   ├── models/                 # Pydantic data models
│   ├── llm/                    # LLM integration (OpenAI + multi-provider)
│   ├── logging/                # Enhanced structured logging
│   └── utils/                  # Core utilities
│
├── app/endpoints/              # FastAPI API endpoints
│   ├── management.py           # Agent management (2200+ lines - needs refactoring)
│   ├── execution.py            # Agent execution endpoints
│   ├── knowledge_bases.py      # Knowledge base API
│   ├── cancellation.py         # Execution cancellation
│   └── ... (12 endpoint modules)
│
├── agents/                     # Agent implementations
│   ├── main_agent.py           # Main coordination agent
│   ├── records_agent.py        # CRM records (accounts, contacts, opportunities)
│   ├── meetings_agent.py       # Meeting management
│   ├── emails_agent.py         # Email operations
│   ├── tasks_agent.py          # Task management
│   ├── research_agent.py       # Web search and research
│   ├── general_sub_agent.py    # General-purpose sub-agent
│   └── secret_agent.py         # Demo agent
│
├── tools/                      # Tool implementations (15 categories)
│   ├── basic/                  # Basic utilities (calculator, weather, etc.)
│   ├── research/               # Web search and research tools
│   ├── salesforce/             # Salesforce CRM tools (18 tools)
│   ├── snowflake/              # Data warehouse integration
│   ├── internal/               # Framework tools (planning, reasoning)
│   ├── gdrive/                 # Google Drive integration
│   ├── youtube/                # YouTube API tools
│   ├── meetings/               # Meeting management tools
│   └── data/                   # Data processing tools
│
├── config/                     # Configuration management
├── core/                       # Core startup and initialization
├── tests/                      # Comprehensive test suite
│   ├── unified_test_runner.py  # Main test runner with profiles
│   ├── unit/                   # Unit tests (17 modules)
│   ├── integration/            # Integration tests (27 modules)
│   ├── api/                    # API endpoint tests (18 modules)
│   ├── core/                   # Core framework tests (41 modules)
│   ├── knowledge/              # Knowledge system tests
│   └── evaluation/             # Performance benchmarks (21 modules)
│
└── knowledge_bases/            # Knowledge base document storage
```

## ⛔ **Execution Cancellation System**

AgentFlow features a robust cooperative cancellation system that allows you to safely cancel any running agent execution without corrupting system state or causing resource leaks.

### Key Features

- **🔄 Universal Cooperative Cancellation**: All executables (agents, tools, sub-agents) check for cancellation at every event
- **⚡ Event-Level Responsiveness**: Cancellation detected immediately during LLM streaming, tool execution, and sub-agent calls  
- **🎯 Granular Control**: Cancel specific executions by call ID or cancel all at once
- **🛡️ Safe & Non-Breaking**: No forceful task termination - graceful exits only
- **📊 Real-time Tracking**: Monitor active executions through API endpoints
- **🔗 Event Integration**: Cancellation events are properly streamed to frontend
- **🧵 Thread-Safe**: Concurrent access to cancellation registry is fully supported

### Usage Examples

**List Active Executions:**
```bash
curl -X GET http://localhost:8000/cancel/active-calls
# Returns: {"success": true, "active_calls": ["call-123", "call-456"], "count": 2}
```

**Cancel Specific Execution:**
```bash
curl -X POST http://localhost:8000/cancel/call-123
# Returns: {"success": true, "message": "Cancellation requested for call call-123", "call_id": "call-123"}
```

**Cancel All Active Executions:**
```bash
curl -X POST http://localhost:8000/cancel/all
# Returns: {"success": true, "message": "Cancellation requested for 2 active calls", "cancelled_calls": ["call-123", "call-456"], "count": 2}
```

### How It Works

1. **Registration**: Every execution automatically registers with a unique `call_id` in the base `Executable` class
2. **Tracking**: The system maintains a registry of active calls with cancellation tokens (`asyncio.Event`)
3. **Universal Checking**: All executables (agents, tools, sub-agents) check for cancellation before processing each event
4. **Event-Level Responsiveness**: Cancellation is detected immediately during streaming operations (LLM responses, tool execution, etc.)
5. **Cleanup**: Automatic deregistration when executions complete (success or cancellation)

### Architecture

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           Cancellation System                                   │
├─────────────────────────────────────────────────────────────────────────────────┤
│  API Layer                     │  Core Layer                │  Execution Layer    │
│  ├── /cancel/{call_id}         │  ├── register_call()       │  ├── Agent._do()    │
│  ├── /cancel/all               │  ├── cancel_call()         │  ├── Tool.run()     │
│  └── /cancel/active-calls      │  └── deregister_call()     │  └── Executable     │
└─────────────────────────────────────────────────────────────────────────────────┘
```

### Error Handling

- **404**: Call ID not found (call may have already completed)
- **500**: System error during cancellation request
- **Graceful Degradation**: Failed cancellations don't affect other operations


## 🛠️ **Creating Custom Tools**

Tools are the building blocks of agent capabilities. Here's how to create a custom tool:

```python
# File: tools/my_custom_tool.py
from framework.tools.decorators import tool
from framework.models.enums import ToolRole

@tool(
    name="my_custom_tool",
    description="A custom tool that processes data and returns results",
    role=ToolRole.UTILITY,
    tags=["custom", "utility"],
    group="Custom Tools"
)
async def my_custom_tool(input_data: str, options: dict = None) -> dict:
    """
    Process input data and return structured results.
    
    Args:
        input_data: The data to process
        options: Optional configuration parameters
        
    Returns:
        Dictionary containing processed results
    """
    # Your tool logic here
    processed_data = f"Processed: {input_data}"
    
    return {
        "result": processed_data,
        "status": "success",
        "metadata": options or {}
    }
```

## 🤖 **Creating Custom Agents**

Agents orchestrate multiple tools to accomplish complex tasks:

```python
# File: agents/my_custom_agent.py
from framework.agents.agent import Agent
from framework.models.agent_models import AgentConfig

# Create agent configuration
config = AgentConfig(
    name="MyCustomAgent",
    description="An agent specialized in custom task processing",
    llm_config={
        "model": "openai/gpt-5-mini",
        "temperature": 0.7,
        "max_tokens": 1500
    },
    enable_planning=True,
    enable_reflection=True,
    enable_retrieval=True,
    max_turns=10
)

# Create agent instance
my_agent = Agent(config=config)

# Register tools with the agent
from tools.my_custom_tool import my_custom_tool
my_agent.register_tool(my_custom_tool)

# The agent is now ready to use!
```

## 🧠 **Adding New LLM Models**

AgentFlow uses a centralized model registry to manage all supported LLM models. To add a new model:

### 1. Edit the Model Registry

Open `framework/llm/model_registry.py` and add your model to `MODEL_REGISTRY`:

```python
# Add both the short name and provider-qualified name
"new-model": ModelSpec("New Model", 128000, "provider", "Description"),
"provider/new-model": ModelSpec(
    "New Model",
    128000,                              # Context window in tokens
    "provider",                          # Provider: openai, anthropic, google, xai
    "Description of the model",
    cost_per_1k_tokens={"input": 0.001, "output": 0.002},  # Cost per 1K tokens
    max_tokens=8192,                     # Max output tokens
    default_temperature=0.7,             # Default temperature
    max_temperature=1.0,                 # Max temperature
),
```

### 2. ModelSpec Fields

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Display name shown in UI |
| `context_window` | Yes | Max input tokens |
| `provider` | Yes | One of: `openai`, `anthropic`, `google`, `xai` |
| `description` | Yes | Short description for UI |
| `cost_per_1k_tokens` | No | Dict with `input` and `output` costs per 1K tokens |
| `max_tokens` | No | Max output tokens |
| `supported_reasoning_efforts` | No | List of supported reasoning levels |
| `default_temperature` | No | Default temperature (0.0-2.0) |
| `min_temperature` / `max_temperature` | No | Temperature bounds |

### 3. Pricing Format

Pricing is stored as **cost per 1,000 tokens**. The UI multiplies by 1000 to display per-million:

```python
# Example: $2.50 per 1M input, $10 per 1M output
cost_per_1k_tokens={"input": 0.0025, "output": 0.01}
```

### 4. Vision Support

If your model supports vision/images, add a pattern to `VISION_PATTERNS`:

```python
VISION_PATTERNS: tuple[str, ...] = (
    "gpt-5",
    "grok-",
    "claude-sonnet-4",
    # Add your pattern here
)
```

### 5. Verification

After adding a model:
1. Restart the backend server
2. Check `GET /models` returns your new model
3. Verify it appears in the UI model selector

## 📊 **Knowledge Base Integration**

AgentFlow includes a powerful knowledge base system with semantic search, retrieval, and **AI-powered document processing**:

```python
from framework.knowledge.knowledge_base import KnowledgeBase

# Create knowledge base with AI processing
kb = KnowledgeBase(
    name="My Knowledge Base", 
    description="Custom knowledge base with AI processing",
    source_paths=["documents/report.pdf", "data/analysis.xlsx"],
    enable_ml_processing=True,        # Enable AI extraction
    enable_table_extraction=True,     # Extract tables from documents
    enable_layout_detection=True      # Extract headers and structure  
)

# Add documents
await kb.add_document(
    content="Your document content here",
    metadata={"source": "document.pdf", "category": "technical"}
)

# Search the knowledge base
results = await kb.search(
    query="What is the process for...",
    limit=5,
    threshold=0.7
)
```

## 🌊 **Streaming and Real-time Updates**

AgentFlow provides real-time streaming for responsive user experiences:

```python
# Stream agent responses — Agent.run(stream=True) yields text chunks
async def stream_agent_response(agent, user_input):
    async for chunk in await agent.run(user_input, stream=True):
        print(chunk, end="", flush=True)
```

## 🔧 **Configuration**

### Environment Variables

Copy `.env.sample` to `.env` and configure:

```env
ENVIRONMENT=development

# API keys (Required)
OPENAI_API_KEY=your_openai_api_key_here
PERPLEXITY_API_KEY=your_perplexity_key_here

# Syncly API internal auth (Optional)
# Required only when agentflow needs trusted backend access to tenant-global integrations.
# In local monorepo development this is auto-discovered from ../api/.env when present.
# INTERNAL_API_TOKEN=your-syncly-internal-api-token

# Salesforce access
# Salesforce credentials are resolved from Syncly API integration records.
# No local Salesforce access/refresh tokens are required for normal local development.

# Logging Configuration (Optional)
LOG_LEVEL=INFO
```

### Agent Configuration

Agents can be configured with various parameters:

```python
from framework.models.agent_models import AgentConfig

config = AgentConfig(
    name="ExampleAgent",
    description="Example agent configuration",
    llm_config={
        "model": "openai/gpt-5.2",
        "temperature": 0.3,
        "max_tokens": 2000
    },
    system_prompt="You are a helpful assistant...",
    enable_planning=True,
    enable_reflection=False,
    enable_retrieval=True,
    max_turns=15,
    max_reflection_attempts=3
)
```

## 🔒 **Security Features**

AgentFlow includes enterprise-grade security features to protect against code injection and ensure safe execution:

### **Secure Code Execution**

- **🛡️ WASM Sandboxing**: Primary execution environment using WebAssembly for complete isolation
- **🔐 RestrictedPython Fallback**: Secure Python execution with restricted operations when WASM is unavailable
- **⏱️ Timeout Protection**: Automatic termination of long-running code execution
- **🚫 Resource Limits**: Memory and CPU constraints to prevent resource exhaustion
- **🔍 Code Validation**: Pre-execution validation and parsing of user-provided code

### **Tool Registration Security**

The dynamic tool registration system has been secured against arbitrary code execution:

```python
# Secure tool registration (automatically handled)
from framework.security.secure_executor import extract_function_securely

# This replaces vulnerable exec() calls with secure WASM execution
secure_function = extract_function_securely(user_code, "tool_function")
```

### **Security Dependencies**

The following security-focused dependencies are included:

```txt
wasm_exec>=0.1.9           # WASM-based secure code execution
wasmtime>=9.0.0,<10.0.0    # WebAssembly runtime (compatible version)
RestrictedPython>=8.0       # Fallback secure Python execution
```

### **Security Best Practices**

- **Input Validation**: All user inputs are validated before processing
- **Sandboxed Execution**: Code execution happens in isolated environments
- **Principle of Least Privilege**: Minimal permissions for code execution
- **Audit Logging**: Security events are logged for monitoring
- **Timeout Enforcement**: Automatic termination of long-running operations

## 🧪 **Testing**

AgentFlow uses a **reorganized test structure** with a **unified test runner** for comprehensive pytest marker categorization and efficient test execution.

### **Test Organization**

Tests are organized by **test type** and **system scope** for better maintainability:

```
tests/
├── unit/           # Fast, isolated unit tests (< 5s)
├── component/      # Component tests with minimal dependencies (10-60s)
├── integration/    # Integration tests between components (30-120s)
├── contract/       # API contract and schema tests
├── e2e/           # End-to-end workflow tests (60-300s+)
├── performance/    # Performance and benchmark tests
└── runners/       # Test execution scripts
```

### **Quick Start - Common Testing Scenarios**
```bash
# 🚀 Default - Core functionality tests (~2-3 min)
python tests/runners/unified_test_runner.py

# ⚡ Quick development feedback (~30 sec)
python tests/runners/unified_test_runner.py --profile quick

# 🏗️ Before commits - CI-safe tests (~10-15 min)
python tests/runners/unified_test_runner.py --profile ci

# 🔍 Full validation - All tests except real APIs (~20-30 min)
python tests/runners/unified_test_runner.py --profile full

# 🌐 Production validation - Real API tests (~10-20 min, requires API keys)
python tests/runners/unified_test_runner.py --profile real
```

### **Category-Based Testing**
```bash
# Test specific functionality areas
python tests/runners/unified_test_runner.py --unit              # Unit tests only
python tests/runners/unified_test_runner.py --core              # Core framework tests
python tests/runners/unified_test_runner.py --integration       # Integration tests
python tests/runners/unified_test_runner.py --api               # HTTP API tests
python tests/runners/unified_test_runner.py --knowledge         # Knowledge base tests
python tests/runners/unified_test_runner.py --evaluation        # Performance benchmarks
```

### **Direct Pytest Usage**
```bash
# Test by category
python -m pytest tests/unit/              # All unit tests
python -m pytest tests/component/         # All component tests
python -m pytest tests/integration/       # All integration tests
python -m pytest tests/contract/          # All contract tests
python -m pytest tests/e2e/              # All end-to-end tests

# Test specific areas
python -m pytest tests/unit/framework/    # Framework unit tests
python -m pytest tests/component/agents/  # Agent component tests
python -m pytest tests/integration/api_integration/  # API integration tests

# With coverage
python -m pytest --cov=framework tests/
```

## 📋 **Development Commands**

### **Linting & Formatting**
```bash
# Format with black
black . --line-length 88

# Lint with ruff (includes import checking)
ruff check . --fix

# Type checking (if configured)
mypy framework/
```

### **Common Development Tasks**
```bash
# Start development server
python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Run quick tests during development
python tests/runners/unified_test_runner.py --profile quick

# Run all tests before committing
python tests/runners/unified_test_runner.py --profile ci
```

## 📚 **API Reference**

### Core Endpoints

- `GET /health` - Health check
- `GET /agent/` - List all agents
- `GET /agent/{agent_id}` - Get one agent
- `POST /agent/{agent_id}/chat` - Chat with agent (supports `stream=true`)
- `GET /agent/{agent_id}/tools` - List agent tools
- `POST /agent/{agent_id}/tools/{tool_id}/run` - Run a specific tool
- `POST /agent/{parent_id}/subagents` - Create a sub-agent
  (the server has no top-level `POST /agent/` for creation)

### Knowledge Base Endpoints

- `GET /api/knowledge-bases` - List knowledge bases
- `GET /api/knowledge-bases/{kb_id}` - Get one knowledge base
- `POST /api/knowledge-bases/create-from-url` - Create KB from a URL
- `POST /api/knowledge-bases/create-from-files` - Create KB from uploaded files
- `POST /api/knowledge-bases/{kb_id}/documents` - Add a document
- `POST /api/knowledge-bases/{kb_id}/search` - Search a knowledge base

### Cancellation Endpoints

- `GET /cancel/active-calls` - List all active agent executions
- `POST /cancel/{call_id}` - Cancel a specific execution by call ID
- `POST /cancel/all` - Cancel all active executions

## 🔍 **Debugging and Monitoring**

### Logging

AgentFlow uses structured JSON logging:

```python
from framework.logging.enhanced_logger import get_logger

logger = get_logger(__name__)

# Log with context
logger.info("Processing user request", extra={
    "user_id": "user123",
    "request_type": "chat",
    "agent_name": "ExampleAgent"
})
```

### Performance Monitoring

Monitor agent performance and tool usage:

```python
# Built-in performance tracking
from framework.streaming.call_tracker import CallTracker

tracker = CallTracker()
# Performance metrics are automatically collected during agent execution
```

## 🔄 **Development Workflow**

1. **Add new tools** in the `tools/` directory
2. **Create agents** in the `agents/` directory
3. **Update models** in `framework/models/` if needed
4. **Add tests** in the `tests/` directory
5. **Update documentation** as needed

## 🚀 **Deployment**

### Production Setup

1. **Set production environment variables**
2. **Use production-grade ASGI server:**
   ```bash
   gunicorn main:app -w 4 -k uvicorn.workers.UvicornWorker
   ```

### Docker Deployment

The project includes a production-ready `Dockerfile`:

```bash
# Build the image
docker build -t agentflow-backend .

# Run the container
docker run -p 8000:8000 -e OPENAI_API_KEY=your_key agentflow-backend

# Or use docker-compose for full stack
docker-compose up
```

## 📖 **Documentation**

- **[LLM Context Guide](CLAUDE.md)** - Comprehensive context guide for AI assistants and LLMs
- **API Documentation** - Available at `http://localhost:8000/docs` when server is running
- **OpenAPI Spec** - Available at `http://localhost:8000/openapi.json`

## 🤝 **Contributing**

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests for new functionality
5. Ensure all tests pass
6. Submit a pull request

## 📄 **License**

This project is proprietary and confidential. All rights reserved.

## 🆘 **Support**

For support and questions:
- Check the documentation in the README and CLAUDE.md
- Review the test examples in `tests/`
- Examine the example implementations in `agents/` and `tools/`

---

**AgentFlow** - Building the future of AI agent interactions, one tool at a time. 🚀 
