# AgentFlow Test Organization Guide

This document outlines the reorganized test structure for the AgentFlow project, designed to provide clear separation of test types and improve maintainability.

## Test Structure Overview

The test directory is organized by **test type** and **system scope** rather than technical implementation, making it easier to understand what each test validates and when to run different test suites.

## Directory Structure

```
tests/
├── README.md                          # This guide
├── conftest.py                       # Root test configuration
├── pytest.ini                       # Pytest configuration
│
├── unit/                             # Pure unit tests (5-10s each)
├── component/                        # Component tests (10-60s each)
├── integration/                      # Integration tests (30-120s each)
├── contract/                         # API contract & schema tests
├── e2e/                             # End-to-end workflow tests
├── performance/                      # Performance & benchmark tests
│
├── fixtures/                         # Test data & fixtures
├── utils/                           # Test utilities & helpers
├── runners/                         # Test execution scripts
└── config/                          # Test configuration files
```

## Test Type Definitions

### Unit Tests (`tests/unit/`)
- **Purpose**: Test individual functions/classes in complete isolation
- **Characteristics**: Fast (<5s), no external dependencies, high coverage
- **Structure**: Organized by framework component
- **When to run**: During development, on every commit

### Component Tests (`tests/component/`)
- **Purpose**: Test single components with minimal external dependencies
- **Characteristics**: Medium speed (10-60s), mocked dependencies
- **Structure**: Organized by major system components
- **When to run**: Before feature completion, in CI

### Integration Tests (`tests/integration/`)
- **Purpose**: Test interactions between multiple components/systems
- **Characteristics**: Slower (30-120s), real services where needed
- **Structure**: Organized by integration scenarios
- **When to run**: Before releases, nightly builds

### Contract Tests (`tests/contract/`)
- **Purpose**: Test API contracts, schemas, and interfaces
- **Characteristics**: Fast (<10s), focused on data structures
- **Structure**: API schemas, model schemas, event schemas
- **When to run**: On API changes, before releases

### End-to-End Tests (`tests/e2e/`)
- **Purpose**: Test complete user workflows and system scenarios
- **Characteristics**: Slow (60-300s), full system integration
- **Structure**: User journeys, system scenarios, acceptance criteria
- **When to run**: Before major releases, staging validation

### Performance Tests (`tests/performance/`)
- **Purpose**: Test system performance, load capacity, benchmarks
- **Characteristics**: Very slow (300s+), resource intensive
- **Structure**: Benchmarks, load tests, evaluation, stress tests
- **When to run**: Performance validation, before production deploy

## Directory Details

### Unit Tests Structure
```
unit/
├── framework/          # Core framework unit tests
├── knowledge/          # Knowledge system unit tests
├── tools/             # Tool system unit tests
└── utils/             # Utility unit tests
```

### Component Tests Structure
```
component/
├── agents/            # Agent component tests
├── knowledge/         # KB component tests
├── tools/            # Tool component tests
└── streaming/        # Streaming component tests
```

### Integration Tests Structure
```
integration/
├── agent_workflows/       # Agent integration tests
├── knowledge_integration/ # Knowledge integration tests
├── api_integration/      # API integration tests
├── external_services/    # External service integration
└── database/            # Database integration tests
```

### Performance Tests Structure
```
performance/
├── benchmarks/          # Performance benchmarks
├── load_tests/         # Load testing
├── evaluation/         # RAG evaluation & analytics
│   └── analytics/
└── stress_tests/       # Stress testing
```

## Running Tests

### Quick Development Feedback
```bash
# Run unit tests only (fastest)
uv run pytest tests/unit/ -v

# Run component tests for specific area
uv run pytest tests/component/agents/ -v
```

### Feature Validation
```bash
# Run unit + component tests
uv run pytest tests/unit/ tests/component/ -v

# Run integration tests for specific workflow
uv run pytest tests/integration/agent_workflows/ -v
```

### Release Validation
```bash
# Run all tests except performance
uv run pytest tests/ --ignore=tests/performance/ -v

# Run contract tests to validate API compatibility
uv run pytest tests/contract/ -v
```

### Performance Analysis
```bash
# Run performance benchmarks
uv run pytest tests/performance/benchmarks/ -v

# Run load tests
uv run pytest tests/performance/load_tests/ -v
```

### Using Test Runners
```bash
# Use the unified test runner with profiles
uv run python tests/runners/unified_test_runner.py --profile quick
uv run python tests/runners/unified_test_runner.py --profile ci
uv run python tests/runners/unified_test_runner.py --profile full
```

## Test Configuration

Each test directory has its own `conftest.py` with appropriate configurations:

- **Unit**: Timeout=5s, mock all external deps
- **Component**: Timeout=30s, mock external services
- **Integration**: Timeout=60s, allow external services
- **Contract**: Timeout=10s, strict schema validation
- **E2E**: Timeout=120s, use real services
- **Performance**: Timeout=300s, benchmark iterations

## Best Practices

### Test Placement Guidelines

**Place in `unit/` if:**
- Testing a single function/method
- No external dependencies
- Runs in <5 seconds
- Can be completely mocked

**Place in `component/` if:**
- Testing a single component/class
- Minimal external dependencies
- Tests component behavior in isolation
- Runs in 10-60 seconds

**Place in `integration/` if:**
- Testing interaction between components
- Requires multiple systems
- Tests data flow between components
- Runs in 30-120 seconds

**Place in `contract/` if:**
- Testing API request/response schemas
- Testing data model validation
- Testing backwards compatibility
- Focused on structure, not behavior

**Place in `e2e/` if:**
- Testing complete user workflow
- Tests from user perspective
- Involves multiple systems end-to-end
- Validates business requirements

**Place in `performance/` if:**
- Testing system performance metrics
- Load/stress testing
- Benchmarking
- Evaluation of algorithms

### Naming Conventions

- Test files: `test_<component>_<functionality>.py`
- Test functions: `test_<action>_<expected_result>()`
- Test classes: `Test<ComponentName><Scenario>`
- Fixtures: `<component>_<resource>`

### Test Organization

- Group related tests in classes
- Use descriptive test names
- Include docstrings for complex test scenarios
- Use appropriate pytest markers
- Follow AAA pattern (Arrange, Act, Assert)

## Migration Guide

This structure represents a migration from the previous organization. During the transition:

1. **Existing tests continue to work** - no immediate changes required
2. **New tests should follow new structure**
3. **Gradual migration** of existing tests to appropriate directories
4. **Update CI/CD** to use new test runners and structure

## Pytest Markers

Common markers used across test types:
- `@pytest.mark.unit` - Unit tests
- `@pytest.mark.integration` - Integration tests
- `@pytest.mark.slow` - Tests taking >30s
- `@pytest.mark.api` - API-related tests
- `@pytest.mark.real_api` - Tests requiring real external APIs
- `@pytest.mark.performance` - Performance tests
- `@pytest.mark.flaky` - Tests that may intermittently fail

## Support

For questions about test organization or placement, refer to this guide or consult the development team.
