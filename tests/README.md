# AgentFlow Test Suite

This directory contains the comprehensive test suite for the AgentFlow framework, organized using professional testing best practices.

## Test Structure

```
tests/
├── unit/           # Fast unit tests (isolated, mocked dependencies)
├── integration/    # Integration tests (component interactions)
├── e2e/           # End-to-end tests (full workflows)
├── fixtures/      # Test data and fixtures
├── utils/         # Test utilities and helpers
├── conftest.py    # Pytest configuration and fixtures
├── pytest.ini    # Pytest settings
└── README.md      # This file
```

## Test Categories

### Unit Tests (`tests/unit/`)
- **Purpose**: Test individual components in isolation
- **Speed**: Fast (< 1 second per test)
- **Dependencies**: Mocked/stubbed
- **Examples**: Agent creation, tool registration, configuration

### Integration Tests (`tests/integration/`)
- **Purpose**: Test component interactions
- **Speed**: Medium (1-10 seconds per test)
- **Dependencies**: Real components, mocked external services
- **Examples**: Agent-tool interactions, service integrations

### End-to-End Tests (`tests/e2e/`)
- **Purpose**: Test complete workflows
- **Speed**: Slow (10+ seconds per test)
- **Dependencies**: Full system, may use real services
- **Examples**: Complete agent conversations, multi-step workflows

## Running Tests

### Quick Start
```bash
# Run all tests
pytest

# Run only unit tests (fast)
pytest -m unit

# Run only integration tests
pytest -m integration

# Run only e2e tests
pytest -m e2e

# Skip real service tests
pytest -m "not real_services"

# Run fast tests only
pytest -m "unit or integration"
```

### Advanced Usage
```bash
# Run with coverage
pytest --cov=framework

# Run with verbose output
pytest -v

# Run specific test file
pytest tests/unit/test_agent_creation.py

# Run specific test
pytest tests/unit/test_agent_creation.py::TestAgentCreation::test_create_basic_agent

# Run tests matching pattern
pytest -k "agent_creation"

# Run tests in parallel (requires pytest-xdist)
pytest -n auto
```

## Test Utilities

The framework provides comprehensive testing utilities in `framework.testing`:

### Mock Services
- `MockLLMService`: Intelligent mock that simulates real LLM behavior
- `MockCallTracker`: Tracks service calls for verification
- `NoOpStreamHandler`: Stream handler for testing

### Test Factories
- `TestServiceFactory`: Creates test services and agents
- `TestDataBuilders`: Builds test data structures

### Test Assertions
- `TestAssertions`: Domain-specific assertions for agents
- Custom assertions for streaming, tool usage, etc.

### Test Helpers
- `quick_agent_test()`: Quick test utility for basic functionality
- `capability_test()`: Test agent capabilities
- `run_agent_with_timeout()`: Run agents with timeout protection

## Writing Tests

### Basic Test Structure
```python
import pytest
from framework.testing import TestServiceFactory, TestAssertions

class TestMyComponent:
    def test_basic_functionality(self, mock_services):
        # Create test objects
        agent = TestServiceFactory.create_test_agent(name="TestAgent")
        
        # Test the functionality
        result = agent.some_method()
        
        # Assert results
        assert result is not None
    
    @pytest.mark.asyncio
    async def test_async_functionality(self, mock_services):
        # Test async functionality
        agent = TestServiceFactory.create_test_agent(name="AsyncAgent")
        
        events = []
        async for event in agent.run("test message"):
            events.append(event)
        
        # Use custom assertions
        TestAssertions.assert_streaming_behavior(events)
```

### Test Fixtures
Common fixtures are available in `conftest.py`:
- `mock_services`: Set up mock services
- `test_agent`: Create a basic test agent
- `test_agent_with_tools`: Create agent with tools
- `temp_dir`: Temporary directory for test files

### Test Markers
Use markers to categorize tests:
```python
@pytest.mark.unit
def test_unit_functionality():
    pass

@pytest.mark.integration
def test_integration_functionality():
    pass

@pytest.mark.e2e
@pytest.mark.slow
def test_e2e_functionality():
    pass

@pytest.mark.real_services
def test_with_real_api():
    pass
```

## Environment Variables

Control test behavior with environment variables:
- `OPENAI_API_KEY`: Required for real service tests
- `SKIP_REAL_SERVICES=true`: Skip tests that use real services
- `TEST_MODE=true`: Enable test mode features

## Best Practices

### Test Organization
1. **One test class per component**: Keep tests focused
2. **Descriptive test names**: Use clear, descriptive names
3. **Test independence**: Each test should be independent
4. **Use appropriate markers**: Mark tests by type and speed

### Test Data
1. **Use fixtures**: Create reusable test data with fixtures
2. **Avoid hardcoded values**: Use constants or generate data
3. **Clean up**: Ensure tests clean up after themselves

### Assertions
1. **Use domain assertions**: Prefer `TestAssertions` over raw asserts
2. **Clear error messages**: Provide helpful assertion messages
3. **Test positive and negative cases**: Test both success and failure

### Performance
1. **Mock external dependencies**: Keep unit tests fast
2. **Use appropriate test types**: Don't make unit tests do integration work
3. **Parallel execution**: Design tests to run in parallel

## Troubleshooting

### Common Issues
1. **Import errors**: Ensure PYTHONPATH includes the project root
2. **Service conflicts**: Use `clean_registry` fixture to avoid conflicts
3. **Timeout issues**: Use `run_agent_with_timeout()` for long-running tests
4. **Async issues**: Use `@pytest.mark.asyncio` for async tests

### Debug Tips
1. **Use pytest -v**: Get verbose output
2. **Use pytest -s**: See print statements
3. **Use pytest --pdb**: Drop into debugger on failure
4. **Check test logs**: Look for error messages in test output

## Migration Guide

### From Legacy Tests
If migrating from legacy test files:
1. Move tests to appropriate category (unit/integration/e2e)
2. Update imports to use new testing utilities
3. Use new fixtures instead of manual setup
4. Add appropriate markers
5. Update assertions to use `TestAssertions`

### Example Migration
```python
# Old style
from framework.testing.test_utils import TestServiceFactory

# New style
from framework.testing import TestServiceFactory, TestAssertions
```

## Contributing

When adding new tests:
1. Choose the appropriate test category
2. Use existing fixtures and utilities
3. Follow naming conventions
4. Add appropriate markers
5. Update documentation if needed

For questions or issues with testing, please refer to the framework documentation or create an issue. 