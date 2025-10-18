# CLAUDE.md - LLM Context Guide for AgentFlow

## Project Overview
AgentFlow is a production-ready AI agent framework built with FastAPI (backend) and Vue.js (frontend). It provides a modular system for creating AI agents with tool-sharing capabilities, knowledge base integration, and real-time streaming.

## Architecture

### Core Components
- **main.py** - FastAPI application entry point, handles server initialization and route registration
- **agents/** - Agent implementations (master_agent, salesforce_agent, meetings_agent, etc.)
- **framework/** - Core framework code
  - `agents/agent.py` - Base Agent class (2600+ lines - needs refactoring)
  - `database/` - PostgreSQL database layer with agent/conversation persistence
  - `tools/` - Tool management and registration system
  - `knowledge/` - Knowledge base and RAG implementation
  - `services/` - Service registry, conversation/agent persistence, approval management
  - `logging/` - Enhanced logging with event types
- **tools/** - Tool implementations organized by category
  - `salesforce/` - Salesforce integration tools
  - `snowflake/` - Data warehouse tools
  - `internal/` - Reasoning, planning, retrieval tools
  - `basic/` - Common utility tools
- **app/endpoints/** - FastAPI route handlers
- **tests/** - Test suite with multiple runners
- **migrations/** - Alembic database migration scripts

### Key Design Patterns

1. **Tool Registration**: Uses decorator pattern
   ```python
   from framework import tool

   @tool(agent="SalesforceAgent")
   def my_tool():
       pass
   ```

2. **Sub-Agent Registration**: Auto-discovery via decorators
   ```python
   from framework import sub_agent

   @sub_agent(master="MasterAgent")
   class MyAgent(Agent):
       pass
   ```

3. **Global Tool Registry**: Shared tool instances with automatic deduplication

## Import Conventions
- **Standard**: All imports are absolute from project root (enforced by ruff linting)
- **First-party modules**: framework, app, tools, agents, config, core
  ```python
  # Correct absolute imports
  from framework.agents.agent import Agent
  from app.endpoints.shared import get_agent_by_id
  from tools.salesforce.core import salesforce_tools

  # ❌ Relative imports are banned by ruff TID rule
  from .agent import Agent
  from ..tools import something
  ```

## Common Commands

### Running the Application
```bash
# Start the FastAPI server
uvicorn main:app --reload --port 8000

# Run with specific environment
ENVIRONMENT=development uvicorn main:app --reload
```

### Testing

AgentFlow uses a **reorganized test structure** with a **unified test runner** for comprehensive pytest marker categorization and efficient test execution.

#### **Test Organization**

Tests are organized by **test type** and **system scope** for better maintainability:

```
tests/
├── unit/           # Fast, isolated unit tests (< 5s)
│   ├── framework/  # Core framework unit tests
│   ├── tools/      # Tool system unit tests
│   ├── utils/      # Utility unit tests
│   └── knowledge/  # Knowledge system unit tests
├── component/      # Component tests with minimal dependencies (10-60s)
│   ├── agents/     # Agent component tests
│   ├── knowledge/  # Knowledge system component tests
│   ├── tools/      # Tool component tests
│   └── streaming/  # Streaming component tests
├── integration/    # Integration tests between components (30-120s)
│   ├── agent_workflows/       # Agent workflow integration
│   ├── knowledge_integration/ # Knowledge integration
│   ├── api_integration/      # API integration
│   ├── external_services/    # External service integration
│   └── database/            # Database integration
├── contract/       # API contract and schema tests
├── e2e/           # End-to-end workflow tests (60-300s+)
│   ├── user_journeys/    # Complete user workflows
│   ├── system_scenarios/ # System-wide scenarios
│   └── acceptance/       # Feature acceptance tests
├── performance/    # Performance and benchmark tests
└── fixtures/      # Test data and fixtures
```

#### **Quick Start - Common Testing Scenarios**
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

#### **Category-Based Testing**
```bash
# Test specific functionality areas
python tests/runners/unified_test_runner.py --unit              # Unit tests only
python tests/runners/unified_test_runner.py --core              # Core framework tests
python tests/runners/unified_test_runner.py --integration       # Integration tests
python tests/runners/unified_test_runner.py --api               # HTTP API tests
python tests/runners/unified_test_runner.py --knowledge         # Knowledge base tests
python tests/runners/unified_test_runner.py --evaluation        # Performance benchmarks

# Combine categories
python tests/runners/unified_test_runner.py --unit --core       # Unit + core tests
python tests/runners/unified_test_runner.py --integration --api # Integration + API tests
```

#### **Speed-Based Testing**
```bash
# Filter by execution time
python tests/runners/unified_test_runner.py --fast              # < 10 seconds each
python tests/runners/unified_test_runner.py --medium            # 10-60 seconds each
python tests/runners/unified_test_runner.py --slow              # 60-300 seconds each

# Combine for balanced testing
python tests/runners/unified_test_runner.py --unit --fast       # Quick unit tests
python tests/runners/unified_test_runner.py --core --medium     # Medium core tests
```

#### **Marker-Based Testing (Advanced)**
```bash
# Test specific features
python tests/runners/unified_test_runner.py --markers streaming     # Streaming functionality
python tests/runners/unified_test_runner.py --markers sub_agents   # Sub-agent coordination
python tests/runners/unified_test_runner.py --markers smoke        # Smoke tests

# Exclude problematic tests
python tests/runners/unified_test_runner.py --exclude-markers flaky    # Skip flaky tests
python tests/runners/unified_test_runner.py --exclude-markers real_api # Skip external API tests

# Complex expressions with pytest directly
pytest -m "unit and not slow"                              # Fast unit tests
pytest -m "core and streaming"                             # Core streaming tests
pytest -m "not real_api and not flaky"                     # CI-safe tests
```

#### **Development Workflow Examples**
```bash
# 🔄 During active development
python tests/runners/unified_test_runner.py --profile quick

# 🧪 Testing specific feature
python tests/runners/unified_test_runner.py --markers streaming --verbose

# 🔍 Before pushing changes
python tests/runners/unified_test_runner.py --profile ci

# 🏗️ Integration testing
python tests/runners/unified_test_runner.py --integration --exclude-markers real_api

# 🚀 Production deployment validation
python tests/runners/unified_test_runner.py --profile real
```

#### **Performance and Debugging Options**
```bash
# Execution control
python tests/runners/unified_test_runner.py --parallel 4            # Custom parallel workers
python tests/runners/unified_test_runner.py --sequential            # Force sequential execution
python tests/runners/unified_test_runner.py --timeout-multiplier 2  # Double timeouts

# Performance monitoring
python tests/runners/unified_test_runner.py --save-baseline         # Save performance baseline
python tests/runners/unified_test_runner.py --compare-baseline      # Compare with baseline

# Detailed output and debugging
python tests/runners/unified_test_runner.py --verbose               # Detailed test output
python tests/runners/unified_test_runner.py --json                  # JSON results for CI/CD
python tests/runners/unified_test_runner.py --save-results          # Save timestamped results

# Information commands
python tests/runners/unified_test_runner.py --list-tests            # Show all available tests
python tests/runners/unified_test_runner.py --list-profiles         # Show all profiles
```

#### **Environment-Specific Testing**
```bash
# Development environment (no external dependencies)
python tests/runners/unified_test_runner.py --no-api-key --no-server

# CI/CD environment (automated, reliable)
python tests/runners/unified_test_runner.py --profile ci --json --save-results

# Staging environment (with services available)
python tests/runners/unified_test_runner.py --profile integration

# Production validation (all services, real APIs)
python tests/runners/unified_test_runner.py --profile real
```

#### **Makefile Integration**
```bash
# Docker-based testing (if using containers)
make test          # Core tests
make test-quick    # Quick development feedback
make test-ci       # CI-safe comprehensive tests
make test-verbose  # Verbose output
```

#### **Common Testing Patterns**

**Daily Development:**
```bash
# 1. Quick feedback during coding
python tests/runners/unified_test_runner.py --profile quick

# 2. Test specific area you're working on
python tests/runners/unified_test_runner.py --markers streaming --verbose

# 3. Before committing changes
python tests/runners/unified_test_runner.py --profile ci
```

**Feature Development:**
```bash
# 1. Start with smoke tests
python tests/runners/unified_test_runner.py --markers smoke

# 2. Test related functionality
python tests/runners/unified_test_runner.py --knowledge  # For KB features
python tests/runners/unified_test_runner.py --api        # For API features

# 3. Full integration testing
python tests/runners/unified_test_runner.py --profile integration
```

**Debugging Test Failures:**
```bash
# 1. Run failed tests with detailed output
python tests/runners/unified_test_runner.py --profile quick --verbose

# 2. Test specific markers to isolate issues
python tests/runners/unified_test_runner.py --markers flaky --verbose

# 3. Run individual test files
pytest tests/core/test_specific_failing_test.py -v -s
```

**Performance Analysis:**
```bash
# 1. Establish baseline
python tests/runners/unified_test_runner.py --save-baseline

# 2. Run tests and compare
python tests/runners/unified_test_runner.py --compare-baseline

# 3. Performance-focused testing
python tests/runners/unified_test_runner.py --markers performance
```

#### **Available Test Profiles**

| Profile | Duration | Description | Use Case |
|---------|----------|-------------|----------|
| `quick` | ~30s | Fast unit tests only | Development feedback |
| `core` | ~2-3min | Unit + core framework tests | Default validation |
| `integration` | ~5-10min | Integration tests with mocks | Component interaction |
| `ci` | ~10-15min | CI-safe comprehensive tests | Automated pipelines |
| `full` | ~20-30min | All tests except real APIs | Pre-deployment validation |
| `real` | ~10-20min | Real API and E2E tests | Production validation |
| `baseline` | ~1-2min | Baseline functionality tests | Regression prevention |
| `search_fixes` | ~2-3min | Search architecture validation | Search feature testing |
| `knowledge_baseline` | ~5-10min | Knowledge framework testing | KB functionality validation |
| `smoke` | ~1min | Critical smoke tests only | Quick sanity checks |

#### **Test Categories & Markers**

**Categories:** `unit`, `core`, `integration`, `api`, `knowledge`, `evaluation`, `real_api`
**Speed:** `fast`, `medium`, `slow`, `very_slow`
**Features:** `streaming`, `sub_agents`, `smoke`, `critical`
**Environment:** `mock_only`, `real_api`, `flaky`

See `tests/TEST_CATEGORIZATION_GUIDE.md` for complete marker documentation.

### Linting & Formatting
```bash
# Format with black
black . --line-length 88

# Lint with ruff (includes relative import checking)
ruff check . --fix

# Check for relative imports specifically
ruff check . --select TID

# Type checking (if mypy configured)
mypy framework/
```

## Environment Setup

1. **Python Version**: 3.11+ required
2. **Virtual Environment**:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Unix/macOS
   .venv\Scripts\activate     # Windows
   ```
3. **Dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
4. **Environment Variables**: Copy `.env.sample` to `.env` and fill in your credentials
5. **Database** (Optional): Set DATABASE_URL for PostgreSQL persistence
   ```bash
   # Local development
   export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/agentflow"

   # Run migrations
   python scripts/db_migrate.py

   # Verify setup
   python scripts/check_database.py
   ```
   Leave DATABASE_URL unset to use in-memory storage (default)

## Configuration Files
- **requirements.txt** - Python dependencies (in root directory)
- **requirements.lock** - Locked dependencies for reproducible installs
- **pyproject.toml** - Black, Ruff, and Pytest configuration
- **.pre-commit-config.yaml** - Pre-commit hooks for code quality
- **.editorconfig** - Consistent formatting across editors/IDEs
- **.env** - Environment variables and API keys (create from .env.sample)

## Database & Storage

### PostgreSQL (Optional - Production Recommended)
- **Setup:** `make db-setup` (creates `agentflow_${USER}` database per developer)
- **Tables:** agents, conversations, messages, tool_calls, execution_metrics, attachments
- **Agent IDs:** Stable IDs from migration `002_seed_default_agents.py`
- **Multi-dev:** Each developer gets isolated database
- **Graceful degradation:** Works without DATABASE_URL (in-memory mode)
- **Local:** PostgreSQL 15+ with PGVector extension required
- **Production:** Fly.io Postgres with PGVector (auto-configured)

### Other Storage
- **DuckDB** - Analytical queries (`uploads/.cache/duckdb/`)
- **ChromaDB** - Optional local vector storage
- **File uploads** - `uploads/` directory
- **Knowledge bases** - `knowledge_bases/` directory

## Knowledge Base System
- Documents stored in `knowledge_bases/` directory
- Supports multiple KB per agent
- Semantic search with hybrid retrieval (dense + sparse)
- Document processing for PDF, DOCX, TXT

## Large Files Needing Refactoring
These files exceed 2000 lines and should be split:
1. `framework/agents/agent.py` (2612 lines)
2. `tools/salesforce/salesforce_metadata.py` (2311 lines)
3. `app/endpoints/management.py` (2202 lines)

## Current TODOs in Codebase
- `app/endpoints/tracked_data_points.py:149` - Filter data points based on agent type
- `app/endpoints/prompts.py:35` - Replace in-memory storage with persistent storage

## Testing Strategy
- **Unit tests** in `tests/unit/`
- **Integration tests** in `tests/integration/`
- **API tests** in `tests/api/`
- **Evaluation benchmarks** in `tests/evaluation/`
- Test markers: `@pytest.mark.integration`, `@pytest.mark.slow`, `@pytest.mark.smoke`

## Debugging Tips

1. **Enable debug logging**:
   ```python
   from framework.logging.enhanced_logger import get_logger
   logger = get_logger(__name__)
   logger.debug("Debug message")
   ```

2. **Check agent registration**:
   ```python
   from framework.registry import Registry
   print(Registry.list_agents())
   ```

3. **Inspect tool availability**:
   ```python
   from framework.tools.tool_manager import ToolManager
   tools = ToolManager.get_tools_for_agent("AgentName")
   ```

## API Documentation
- Swagger UI: http://localhost:8000/docs
- ReDoc: http://localhost:8000/redoc
- API includes endpoints for:
  - Agent management (`/api/agents/`)
  - Execution (`/api/execute/`)
  - Knowledge bases (`/api/knowledge-bases/`)
  - Attachments (`/api/attachments/`)

## Performance Considerations
- Tool sharing reduces memory footprint
- Streaming responses via SSE for real-time updates
- Token-based memory management with summarization
- Async operations throughout

## Security Notes
- Never commit real credentials (use .env)
- API keys should be environment-specific
- Salesforce tokens require refresh handling
- File uploads validated and sandboxed

## Known Issues & Limitations
1. Some relative imports need standardization
2. Large files need refactoring for better maintainability
3. Test organization could be simplified
4. Missing pre-commit hooks for automated quality checks
5. No comprehensive type hints in some modules

## Quick Troubleshooting

**Import errors**: Ensure you're running from project root and virtual environment is activated

**Tool not found**: Check tool registration and agent parameter in @tool decorator

**Knowledge base issues**: Verify PostgreSQL is running and PGVector extension installed

**Streaming not working**: Check CORS settings and ensure SSE endpoint is used

**Memory issues**: Large files may cause issues - use chunking for document processing

## Development Workflow
0. This is a python environment, use python3 and ensure you are using the virtual environment by doing `source .venv/bin/activate`
1. Create feature branch from main
2. Set up database (optional): `export DATABASE_URL="postgresql://localhost/agentflow"`
3. Run migrations (if using database): `python scripts/db_migrate.py`
4. Write tests for new functionality (**MUST follow Testing Standards below**)
5. Implement feature with proper logging
6. Run test suite
7. Format with black
8. Create PR with clear description

## Database Operations

### Agent Persistence

Agent IDs are stored in the database. Default agents are seeded by migration `002_seed_default_agents.py` with stable IDs:
- MainAgent: `314c9222-262c-4110-822f-f81e34b7859f`
- MeetingsAgent: `038f1be6-fe25-4fc2-af2b-6c9666705ec1`
- SalesforceAgent: `7fa82919-7a1f-4a8e-ab07-7ab97498d2ed`
- WordOfTheDayAgent: `d7908fea-8020-4832-be39-7e329947662e`

Query agents:
```bash
psql $DATABASE_URL -c "SELECT agent_id, name FROM agents;"
```

### Migrations

#### Quick Commands (Makefile)
```bash
# Setup and migration
make db-setup      # Automated local PostgreSQL setup
make db-migrate    # Run all pending migrations
make db-check      # Verify database health

# Migration management
make db-current    # Show current migration revision
make db-history    # Show migration history
make db-heads      # Check for migration conflicts (multi-dev)
make db-upgrade    # Upgrade to latest migration
make db-downgrade  # Rollback one migration

# Database access
make db-shell-local  # PostgreSQL shell (local)
make db-shell        # PostgreSQL shell (Docker)
make db-reset        # Reset database (WARNING: deletes all data)
```

#### Creating New Migrations
```bash
# Auto-generate migration from model changes
alembic revision --autogenerate -m "add user preferences table"

# Create empty migration (for data migrations)
alembic revision -m "migrate user data format"

# Always check the generated migration file!
# Alembic may miss some changes or generate incorrect code
```

#### Multi-Developer Workflow

**IMPORTANT**: In a multi-developer environment, migration conflicts can occur when multiple developers create migrations simultaneously.

**Before Creating a Migration:**
```bash
# 1. Pull latest changes
git pull origin main

# 2. Check for conflicts
make db-heads  # Should show single head

# 3. If multiple heads exist, resolve before creating new migration
```

**Handling Migration Conflicts:**
```bash
# Check if conflicts exist
alembic heads  # Multiple heads = conflict

# View the conflicting migrations
alembic history --verbose

# Merge the conflicting heads
alembic merge -m "merge migration heads" <rev1> <rev2>

# This creates a new migration that merges both branches
# Commit and push the merge migration

# Update your database
alembic upgrade head
```

**CI Conflict Detection:**
The CI pipeline automatically detects migration conflicts and will fail the build if multiple heads are found. This prevents merging conflicting migrations.

#### Migration Best Practices

**DO:**
- ✓ Pull latest before creating migrations
- ✓ Check `make db-heads` before creating new migrations
- ✓ Review auto-generated migrations carefully
- ✓ Test migrations locally before committing
- ✓ Use descriptive migration messages
- ✓ Include both upgrade() and downgrade() paths
- ✓ Test the downgrade path works

**DON'T:**
- ✗ Edit existing migrations after they're merged to main
- ✗ Skip testing migrations locally
- ✗ Create data migrations without backups
- ✗ Use string literals for SQL defaults (use `sa.text()`)
- ✗ Ignore migration conflicts

#### Common Migration Operations
```bash
# Show current migration state
alembic current

# Show migration history
alembic history --verbose

# Upgrade to specific revision
alembic upgrade <revision>

# Downgrade to specific revision
alembic downgrade <revision>

# Downgrade one step
alembic downgrade -1

# Show SQL without executing
alembic upgrade head --sql

# Stamp database with revision (without running migration)
alembic stamp head
```

#### Troubleshooting Migrations

**"Multiple heads" error:**
```bash
# Check conflicting heads
alembic heads

# Merge them
alembic merge -m "merge heads" <rev1> <rev2>
alembic upgrade head
```

**"Can't locate revision" error:**
```bash
# Database is out of sync with migration files
# Check current state
alembic current

# If database has revision not in files, you may need to:
# 1. Restore migration files from git history
# 2. Or stamp database to correct revision
alembic stamp <known_good_revision>
```

**Migration fails partway through:**
```bash
# Check what revision database thinks it's at
alembic current

# If it's at the failed migration, stamp it back
alembic stamp <previous_revision>

# Fix the migration file
# Then try again
alembic upgrade head
```

#### Testing Migrations
```bash
# Test migration on fresh database
createdb agentflow_test
export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/agentflow_test"
python scripts/db_migrate.py

# Test downgrade works
alembic downgrade -1
alembic upgrade head

# Clean up
dropdb agentflow_test
```

## Testing Standards & Requirements

### **CRITICAL: Test Quality Rules**
All tests MUST follow these strict standards to prevent regression in test quality:

#### **❌ NEVER Write These Tests (Security Theater)**
1. **Ping Tests**: Tests that only check if endpoints return 200/404
2. **Fake Data Tests**: Tests using hardcoded IDs like "test-approval-123"
3. **Trivial Assertions**: Tests that pass with any JSON response (`isinstance(data, dict)`)
4. **Skip-Heavy Tests**: Tests that skip when services aren't configured

#### **✅ ALWAYS Write These Tests (Real Protection)**
1. **Real Workflow Tests**: Test complete business processes end-to-end
2. **Real Data Integration**: Use `RealTestDataFactory` for actual test data
3. **Business Logic Validation**: Test state changes and business rules
4. **Regression Protection**: Tests that would fail if features break

#### **Mandatory Test Checklist**
Before ANY test is merged, verify:
- [ ] Uses `RealTestDataFactory` for test data creation
- [ ] No hardcoded fake IDs (check for "test-123", "fake-", "mock-")
- [ ] Tests validate business logic, not just HTTP status
- [ ] Test would catch regressions if feature broke
- [ ] Real state changes verified (files created/deleted, DB updated, etc.)
- [ ] No tests skip due to missing configuration

#### **Test Data Requirements**
- **MUST** use real UUIDs, not hardcoded strings
- **MUST** use recent timestamps, not old/fake dates
- **MUST** create actual files/databases/resources for testing
- **MUST** validate using `TestDataValidator`
- **MUST** clean up test resources after completion

#### **Quality Enforcement**
- Any test violating these rules will be rejected
- Use `tests/utils/real_data_factory.py` for ALL test data
- Follow examples in `tests/TESTING_GUIDELINES.md`
- Self-validate tests using patterns in `tests/integration/test_data_factory_validation.py`

### **Testing Reference Files**
- **Guidelines**: `tests/TESTING_GUIDELINES.md` - Comprehensive testing standards
- **Data Factory**: `tests/utils/real_data_factory.py` - Create real test data
- **Examples**: `tests/integration/test_real_approval_workflows.py` - Real workflow tests
