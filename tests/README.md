# AgentFlow Test Suite

This directory contains the comprehensive test suite for the AgentFlow framework, organized for maximum clarity and efficiency.

## 🧹 Test Organization Background

This test suite was comprehensively reorganized to eliminate confusion and improve maintainability:

### ✅ **What We Kept** (Essential Tests Only)
- **Knowledge Base Tests**: Core functionality and search features
- **Configuration Endpoints**: API testing for agent configuration
- **Agent Walkthroughs**: End-to-end workflow demonstrations

### ❌ **What We Removed** (30+ Scattered Files)
- **From agentflow/ root**: 15+ test files including `test_api_working_endpoints.py`, `test_decorated_agent_llm.py`, `test_both_decorators.py`, etc.
- **From agent/ root**: 4 planning test files (`test_end_to_end_planning.py`, `test_planning_real.py`, etc.)
- **Log files**: All `.log` files and `test_output.log`
- **Redundant structure**: Confusing unit/integration/e2e hierarchy

### 🎉 **Results**
- **Reduction**: 30+ scattered files → 7 organized essential tests
- **Structure**: Clean 3-category system (api/core/examples)
- **Execution**: Single command runs all tests with detailed reporting
- **Maintainability**: Clear documentation and easy extension

## 🏗️ Test Structure

```
tests/
├── api/                    # API endpoint tests
│   ├── test_config_endpoints.py      # Agent configuration endpoints
│   └── test_knowledge_base_api.py    # Knowledge base REST APIs
├── core/                   # Core framework tests  
│   ├── test_knowledge_base.py        # Knowledge base functionality
│   ├── test_knowledge_base.ipynb     # Interactive KB testing
│   └── test_agent_execution.py      # Agent execution flows
├── examples/               # Example walkthroughs
│   ├── agent_walkthrough_mock.py     # Mock service walkthrough
│   ├── agent_walkthrough_real.py     # Real service walkthrough  
│   └── agent_walkthrough.ipynb       # Interactive walkthrough
├── fixtures/               # Test data and fixtures
│   └── sample_documents/             # Sample files for testing
├── utils/                  # Test utilities and helpers
└── run_tests.py           # Main test runner
```

## 🎯 Test Categories

### 🌐 API Tests (`tests/api/`)
- **Purpose**: Test REST API endpoints
- **Speed**: Medium (requires running server)
- **Dependencies**: Backend server on localhost:8000
- **Examples**: Configuration endpoints, knowledge base CRUD

### 🔧 Core Tests (`tests/core/`)
- **Purpose**: Test core framework functionality
- **Speed**: Fast to Medium
- **Dependencies**: Framework components only
- **Examples**: Knowledge base operations, agent creation, error handling & validation, production readiness

### 📚 Examples (`tests/examples/`)
- **Purpose**: End-to-end workflow demonstrations
- **Speed**: Slow (full workflows)
- **Dependencies**: May use real services
- **Examples**: Complete agent conversations, multi-step workflows

## 🚀 Running Tests

### Quick Start
```bash
# Run all tests
python tests/run_tests.py

# Run specific category
python tests/run_tests.py --api          # API tests only
python tests/run_tests.py --core         # Core tests only  
python tests/run_tests.py --examples     # Example walkthroughs

# Run specific test
python tests/api/test_config_endpoints.py
python tests/core/test_knowledge_base.py
```

### Interactive Testing
```bash
# Start Jupyter for interactive testing
jupyter notebook tests/core/test_knowledge_base.ipynb
jupyter notebook tests/examples/agent_walkthrough.ipynb
```

## 🔧 Prerequisites

### For API Tests
```bash
# Start the backend server
cd agentflow
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### For Real Service Tests
```bash
# Set your OpenAI API key
export OPENAI_API_KEY="your-api-key-here"
# Or add to .env file
echo "OPENAI_API_KEY=your-api-key-here" >> .env
```

### Install Dependencies
```bash
# Install all required packages
pip install -r config/requirements.txt
```

## 📊 Test Categories Explained



### 🌐 API Tests
**What they test:**
- REST endpoint functionality
- Request/response validation  
- Authentication and authorization
- Error handling
- API contract compliance

**When to run:**
- Before deploying API changes
- After modifying endpoints
- For integration testing with frontend

**Example output:**
```
🚀 Configuration Endpoints Test
✅ Server is running
✅ Created agent with ID: abc123
✅ Agent configuration retrieved successfully
✅ Sub-agent configuration retrieved successfully
🎉 ALL TESTS PASSED!
```

### 🔧 Core Tests
**What they test:**
- Knowledge base creation and search
- Agent execution and capabilities
- Framework component interactions
- Internal tool functionality

**When to run:**
- During development
- Before committing changes
- For regression testing

**Example output:**
```
🔧 Knowledge Base Fundamentals Test
✅ KB Creation & Initialization: 12 passed
✅ Registry Operations: 8 passed  
✅ Search Functionality: 15 passed
📊 Overall Success Rate: 100.0%
```

### 📚 Examples
**What they test:**
- Complete end-to-end workflows
- Real-world usage scenarios
- Integration with external services
- User experience flows

**When to run:**
- Before releases
- For manual testing
- For demonstration purposes

## 🔍 Debugging Failed Tests

### API Test Failures
1. **Check server status:**
   ```bash
   curl http://localhost:8000/
   ```

2. **Check server logs:**
   ```bash
   # Server should show request logs
   ```

3. **Verify endpoints:**
   ```bash
   curl http://localhost:8000/docs  # Swagger UI
   ```

### Core Test Failures
1. **Check imports:**
   ```bash
   cd agentflow
   python -c "from framework.knowledge.knowledge_base import KnowledgeBase"
   ```

2. **Check file paths:**
   ```bash
   ls tests/fixtures/sample_documents/
   ```

3. **Run with verbose output:**
   ```bash
   python tests/core/test_knowledge_base.py --verbose
   ```

### Example Test Failures
1. **Check API key:**
   ```bash
   echo $OPENAI_API_KEY
   ```

2. **Check network connectivity:**
   ```bash
   curl https://api.openai.com/v1/models
   ```

## 🛠️ Adding New Tests

### API Tests
```python
# tests/api/test_new_endpoints.py
import requests

def test_new_endpoint():
    response = requests.get("http://localhost:8000/new-endpoint")
    assert response.status_code == 200
```

### Core Tests  
```python
# tests/core/test_new_feature.py
from framework.new_feature import NewFeature

def test_new_feature():
    feature = NewFeature()
    result = feature.do_something()
    assert result is not None
```

### Examples
```python
# tests/examples/new_walkthrough.py
from examples.agent_walkthrough import run_example

def demonstrate_new_workflow():
    result = run_example("new workflow")
    print(f"Workflow result: {result}")
```

## 📈 Test Results

Each test provides:
- ✅ **Pass/Fail tracking** - Clear success indicators
- ⏱️ **Execution timing** - Performance monitoring  
- 📊 **Coverage metrics** - Feature coverage tracking
- 🔍 **Error details** - Debugging information
- 📝 **Summary reporting** - Overall results

## 🎉 Benefits of This Structure

### ✅ **Clarity**
- Clear purpose for each test category
- Easy to find the right test for your needs
- Intuitive directory naming

### ✅ **Efficiency**
- Centralized test runner with detailed reporting
- No duplicate or redundant tests
- Fast execution with targeted testing

### ✅ **Maintainability**
- Well-documented test purposes
- Easy to add new tests in correct category
- Clear separation of concerns

### ✅ **Developer Experience**
- Simple commands to run tests
- Interactive notebooks for exploration
- Comprehensive documentation and troubleshooting

## 🎯 Best Practices

1. **Run tests before committing** - Ensure your changes don't break existing functionality
2. **Use appropriate test types** - API tests for endpoints, core tests for logic
3. **Keep tests independent** - Each test should work in isolation
4. **Use descriptive names** - Test names should clearly indicate what they test
5. **Add tests for new features** - Every new feature should have corresponding tests

---

🎯 **Testing is essential for maintaining a reliable AI agent framework!** Use these tests to ensure your agents work correctly across all scenarios. 