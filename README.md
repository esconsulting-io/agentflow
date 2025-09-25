# AgentFlow

A powerful, production-ready AI agent framework that integrates OpenAI's GPT models with custom tools for enhanced functionality and task automation. Built with FastAPI and Vue.js.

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

## 🚀 Developer Onboarding (0 → 1)
Follow these steps to get a fully-functional local environment running in **≤10 minutes**.

1. **Clone the repo & enter project root**
   ```bash
   git clone https://github.com/SynclyUS/agentflow.git
   cd agentflow
   ```
2. **Install required runtimes**
   - **Python 3.11+** – recommended via [`pyenv`](https://github.com/pyenv/pyenv)
   - **Node.js 24.3.0** – recommended via [`nvm`](https://github.com/nvm-sh/nvm)
3. **Create & activate a virtual environment** (backend)
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   ```
4. **Install Python dependencies**
   ```bash
   pip install --upgrade pip wheel
   pip install -r requirements.txt
   # For exact reproducible installs: pip install -r requirements.lock
   ```
5. **Copy environment template & add secrets**
   ```bash
   cp .env.example .env
   # Mandatory keys ➜ OPENAI_API_KEY, PERPLEXITY_API_KEY
   # Optional: LOG_LEVEL, DATABASE_URL, FRONTEND_URL, …
   ```
6. **Start the backend (FastAPI + SSE streaming)**
   ```bash
   python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
   # Backend now live at http://localhost:8000
   ```
7. **Launch the frontend (Vue 3 + Vite)**
   ```bash
   cd ../agentflow-ui
   npm install
   npm run dev
   # Frontend at http://localhost:5173
   ```
8. **Run the full test suite** (commit gate)
   ```bash
   cd ../agentflow
   python -m pytest -q
   ```
9. **Coding conventions**
   - **Black + isort** formatting (`black . && isort .`)
   - **Conventional commits** ([type]: subject)
   - Create feature branch off `agent-refactor`, open PR → **all tests must pass**

> 💡 Tip: For common tasks (lint, tests, docs) see `Makefile`.

## 🏗️ **Architecture Overview**

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                                AgentFlow                                        │
├─────────────────────────────────────────────────────────────────────────────────┤
│  Frontend (Vue.js)                    │  Backend (FastAPI)                       │
│  ├── Chat Interface                   │  ├── Agent Framework                     │
│  ├── Knowledge Base Management        │  ├── Tool System                         │
│  ├── Real-time Timeline               │  ├── Streaming Engine                    │
│  └── Settings & Configuration         │  └── Knowledge Base API                  │
└─────────────────────────────────────────────────────────────────────────────────┘
```

## 🧠 **Enhanced Memory Management**

AgentFlow features a sophisticated memory management system that intelligently handles conversation history:

- **🎯 Token-Based Limits**: Precise memory management using token counting instead of simple message limits
- **📝 LLM-Based Summarization**: Intelligent conversation summarization to preserve context while reducing memory usage
- **🔄 Smart Context Preservation**: Maintains tool call integrity and recent conversation turns
- **⚡ Async Support**: Modern async/await patterns for memory operations
- **🛠️ Hybrid Strategies**: Multiple memory management approaches for different use cases
- **🔧 Backward Compatible**: All existing code continues to work without modification

**Usage Examples:**
```python
# Basic usage (unchanged)
memory_manager = ConversationMemoryManager()
pruned_messages = memory_manager.prune_conversation(messages)

# Enhanced usage with token limits and summarization
config = MemoryConfig(
    max_token_limit=4000,
    target_tokens=2500,
    enable_summarization=True
)
memory_manager = ConversationMemoryManager(config=config)
pruned_messages = await memory_manager.aprune_conversation(messages)
```

## 📁 **Project Structure**

```
agentflow/
├── README.md                     # This file
├── CLAUDE.md                    # LLM context guide for AI assistants
├── pyproject.toml               # Python project configuration
├── requirements.txt             # Python dependencies
├── requirements.lock            # Locked dependencies for reproducible builds
├── .pre-commit-config.yaml      # Pre-commit hooks configuration
├── .editorconfig                # Consistent formatting across editors
├── .env.example                 # Environment variables template
├── .gitignore                   # Git ignore patterns
├── uploads/                     # File uploads and knowledge base storage
│   ├── .cache/                  # Cache directory for embeddings and indexes
│   │   ├── knowledge/           # Knowledge base cache files
│   │   └── flashrank/           # Reranker model cache
│   └── knowledge_bases/         # Knowledge base document storage
│
├── framework/                   # Core agent framework
│   ├── agents/                  # Agent implementations
│   │   ├── agent.py             # Main agent class
│   │   ├── sub_agent.py         # Sub-agent implementation
│   │   ├── conversation_memory.py # Enhanced conversation memory management
│   │   └── capabilities/        # Agent capabilities (moved to framework/knowledge/)
│   ├── knowledge/               # Knowledge base system
│   │   ├── knowledge_base.py    # Main knowledge base class
│   │   ├── base.py              # Base classes for knowledge components
│   │   ├── embedders/           # Text embedding implementations
│   │   ├── rerankers/           # Result reranking implementations
│   │   ├── sources/             # Document source processors
│   │   └── vectordb/            # Vector database implementations
│   ├── tools/                   # Tool system
│   │   ├── base_tool.py         # Base tool class
│   │   ├── tool_executor.py     # Tool execution engine
│   │   ├── tool_manager.py      # Tool registry and management
│   │   └── decorators.py        # Tool decorators
│   ├── models/                  # Data models
│   │   ├── agent_models.py      # Agent configuration models
│   │   ├── core_models.py       # Core system models
│   │   ├── enums.py             # System enumerations
│   │   └── stream_models.py     # Streaming data models
│   ├── llm/                     # LLM integration
│   │   ├── llm_service.py       # LLM service interface
│   │   ├── openai_utils.py      # OpenAI utilities
│   │   └── retry_manager.py     # Retry logic for LLM calls
│   ├── streaming/               # Streaming system
│   │   ├── enhanced_logger.py   # Enhanced logging with streaming
│   │   ├── progress.py          # Progress tracking
│   │   └── streamable.py        # Streamable interface
│   └── utils/                   # Utility functions
│       ├── file_utils.py        # File handling utilities
│       ├── schema_utils.py      # Schema generation utilities
│       └── serialization.py    # Data serialization utilities
│
├── app/                         # FastAPI application
│   ├── main.py                  # FastAPI app entry point
│   └── endpoints/               # API endpoints
│       ├── agents.py            # Agent management endpoints
│       └── knowledge_bases.py   # Knowledge base endpoints
│
├── agents/                      # Agent implementations
│   ├── master_agent.py          # Master coordination agent
│   └── salesforce_agent.py      # Salesforce integration agent
│
├── tools/                       # Tool implementations
│   ├── basic/                   # Basic utility tools
│   │   ├── calculator.py        # Calculator tool
│   │   ├── weather.py           # Weather information tool
│   │   └── text_to_structured_data.py # Text parsing tool
│   ├── research/                # Research and web tools
│   │   ├── search_web.py        # Web search tool
│   │   ├── deep_research.py     # Deep research tool
│   │   └── url_context.py       # URL content extraction
│   ├── salesforce/              # Salesforce integration tools
│   │   ├── salesforce_client.py # Salesforce API client
│   │   ├── account_summary.py   # Account summary tool
│   │   └── rep_business_summary.py # Rep business summary tool
│   └── internal/                # Internal framework tools
│       ├── planning.py          # Planning capability
│       ├── reasoning.py         # Reasoning capability
│       ├── reflection.py        # Reflection capability
│       └── retrieval.py         # Knowledge retrieval
│
├── tests/                       # Test suite
│   ├── unit/                    # Unit tests
│   ├── integration/             # Integration tests
│   └── e2e/                     # End-to-end tests
│
├── agentflow-ui/               # Vue.js frontend
│   ├── src/
│   │   ├── components/          # Vue components
│   │   │   ├── chat/            # Chat interface components
│   │   │   ├── modals/          # Modal dialogs
│   │   │   └── shared/          # Shared components
│   │   ├── composables/         # Vue composables
│   │   ├── pages/               # Page components
│   │   ├── stores/              # Pinia stores
│   │   ├── types/               # TypeScript types
│   │   └── utils/               # Frontend utilities
│   ├── package.json             # Frontend dependencies
│   └── vite.config.ts           # Vite configuration
│
└── CLAUDE.md                    # LLM context guide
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

## 🚀 **Quick Start**

### Prerequisites

- **Python 3.11+** (Required for modern asyncio features)
- **Node.js 24.3.0** (For frontend development)
- **OpenAI API Key** (For AI capabilities)

### Backend Setup

1. **Clone and navigate to the project:**
   ```bash
   git clone [your-repo-url]
   cd agentflow
   ```

2. **Create and activate virtual environment:**
   ```bash
   python -m venv .venv
   
   # On macOS/Linux:
   source .venv/bin/activate
   
   # On Windows:
   .venv\Scripts\activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Set up environment variables:**
   ```bash
   cp .env.example .env
   # Edit .env and add your OPENAI_API_KEY
   ```

5. **Run the backend server:**
   ```bash
   cd agentflow
   python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
   ```

**Backend runs on** `http://localhost:8000`

### Frontend Setup

1. **Navigate to frontend directory:**
   ```bash
   cd agentflow-ui
   ```

2. **Install dependencies:**
   ```bash
   npm install
   ```

3. **Run development server:**
   ```bash
   npm run dev
   ```

**Frontend runs on** `http://localhost:5173`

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
        "model": "gpt-4o-mini",
        "temperature": 0.7,
        "max_tokens": 1500
    },
    enable_planning=True,
    enable_reasoning=True,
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
# Stream agent responses
async def stream_agent_response(agent, user_input):
    async for event in agent.run(user_input, stream=True):
        # Process streaming events
        if event.type == "content":
            print(f"Agent: {event.content}")
        elif event.type == "progress":
            print(f"Progress: {event.content}")
        elif event.type == "tool_call":
            print(f"Using tool: {event.content}")
```

## 🔧 **Configuration**

### Environment Variables

Create a `.env` file in the project root:

```env
# OpenAI Configuration
OPENAI_API_KEY=your_openai_api_key_here

# Logging Configuration
LOG_LEVEL=INFO
LOG_FILE_PATH=logs/agentflow.log

# Database Configuration (if needed)
DATABASE_URL=sqlite:///agentflow.db

# Frontend Configuration
FRONTEND_URL=http://localhost:5173
```

### Agent Configuration

Agents can be configured with various parameters:

```python
from framework.models.agent_models import AgentConfig

config = AgentConfig(
    name="ExampleAgent",
    description="Example agent configuration",
    llm_config={
        "model": "gpt-4o",
        "temperature": 0.3,
        "max_tokens": 2000
    },
    system_prompt="You are a helpful assistant...",
    enable_planning=True,
    enable_reasoning=True,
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

Run the comprehensive test suite:

```bash
# Run all tests
python -m pytest

# Run specific test categories
python -m pytest tests/unit/              # Unit tests
python -m pytest tests/integration/       # Integration tests
python -m pytest tests/e2e/              # End-to-end tests

# Run with coverage
python -m pytest --cov=framework tests/

# Run frontend tests
cd agentflow-ui
npm test
```

## 📋 **Knowledge Framework Development Guide**

For detailed development practices and quality standards for the Knowledge Base system, see:
- **[DEVELOPMENT_GUIDE.md](DEVELOPMENT_GUIDE.md)** - Complete development workflow, testing standards, and quality assurance practices
- **[framework/knowledge/README.md](agentflow/framework/knowledge/README.md)** - Knowledge framework architecture and data flow documentation
- **[framework/knowledge/REVIEW_FRAMEWORK.md](agentflow/framework/knowledge/REVIEW_FRAMEWORK.md)** - Systematic code review tools and checklists

### **Quick Quality Checks**
```bash
# Run complete integration test suite
cd agentflow/framework/knowledge
python tools/integration_test_runner.py --all

# Verify data contracts
python tools/contract_verifier.py --all

# Inspect component data structures
python tools/data_inspector.py --component [component_name]
```

## 📚 **API Reference**

### Core Endpoints

- `GET /health` - Health check
- `GET /agents` - List all agents
- `POST /agents/{agent_id}/run` - Run agent with streaming
- `POST /agents/{agent_id}/chat` - Chat with agent
- `GET /agents/{agent_id}/tools` - List agent tools
- `POST /agents/{agent_id}/tools/{tool_name}/run` - Run specific tool

### Knowledge Base Endpoints

- `GET /knowledge-bases` - List knowledge bases
- `POST /knowledge-bases` - Create knowledge base
- `POST /knowledge-bases/{kb_id}/documents` - Add document
- `POST /knowledge-bases/{kb_id}/search` - Search knowledge base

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
3. **Build frontend for production:**
   ```bash
   cd agentflow-ui
   npm run build
   ```

### Docker Deployment

```dockerfile
# Dockerfile example
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

## 📖 **Documentation**

- **[LLM Context Guide](CLAUDE.md)** - Context guide for AI assistants and LLMs
- **[Development Guide](DEVELOPMENT_GUIDE.md)** - Development best practices and patterns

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