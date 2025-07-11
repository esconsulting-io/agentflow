# AgentFlow Test Suite

A comprehensive, well-organized test suite for the AgentFlow framework, designed for maximum clarity, reliability, and maintainability.

## 🎯 **Testing Philosophy**

Our testing approach follows a **three-tier structure** that provides comprehensive coverage while maintaining simplicity:

1. **🔧 Core Tests** - Framework functionality without external dependencies
2. **🌐 API Tests** - REST API endpoints and HTTP interface validation  
3. **📚 Examples** - End-to-end workflows demonstrating real-world usage

## 🏗️ **Directory Structure**

```
tests/
├── README.md                    # This file - testing overview and guide
├── run_tests.py                 # Centralized test runner
├── conftest.py                  # Shared pytest configuration and fixtures
├── 
├── core/                        # Core framework tests
│   ├── test_knowledge_base_fundamentals.py    # Knowledge base core functionality
│   ├── test_search_features.py               # Search and retrieval features
│   └── *.ipynb                              # Interactive notebooks for development
├── 
├── api/                         # API endpoint tests
│   ├── test_config_endpoints.py             # Configuration endpoints
│   └── test_api_comprehensive.py            # All API endpoints (consolidated)
├── 
├── examples/                    # End-to-end example workflows
│   ├── agent_walkthrough_mock.py            # Mock service walkthrough (26 tests)
│   ├── agent_walkthrough_real.py            # Real OpenAI integration (22 tests)
│   └── agent_walkthrough.ipynb              # Interactive walkthrough
├── 
├── fixtures/                    # Test data and sample files
│   └── sample_documents/                    # Sample documents for testing
├── 
└── utils/                       # Test utilities and helpers
    ├── enhanced_mock_service.py             # Enhanced mock services
    ├── test_factories.py                   # Test data factories
    └── test_helpers.py                     # Common test utilities
```

## 🔧 **Test Categories**

### 1. 🔧 **Core Tests** (`tests/core/`)
- **Purpose**: Test framework components in isolation
- **Speed**: Fast (< 30 seconds)
- **Dependencies**: Framework only, no external services
- **Focus**: Knowledge base, agents, tools, core functionality

**Files:**
- `test_knowledge_base_fundamentals.py` - Knowledge base CRUD operations
- `test_search_features.py` - Search, retrieval, and ranking features

### 2. 🌐 **API Tests** (`tests/api/`)
- **Purpose**: Test REST API endpoints and HTTP interface
- **Speed**: Medium (30-60 seconds)
- **Dependencies**: Backend server running on localhost:8000
- **Focus**: HTTP endpoints, request/response validation, API contracts

**Files:**
- `test_config_endpoints.py` - Configuration and management endpoints
- `test_api_comprehensive.py` - **Consolidated API testing** (all endpoints)

### 3. 📚 **Examples** (`tests/examples/`)
- **Purpose**: End-to-end workflow validation and demonstrations
- **Speed**: Slow (2-5 minutes)
- **Dependencies**: Mock services OR real OpenAI API
- **Focus**: Complete workflows, real-world usage patterns

**Files:**
- `agent_walkthrough_mock.py` - **26 comprehensive tests** with mock services
- `agent_walkthrough_real.py` - **22 comprehensive tests** with real OpenAI API
- `agent_walkthrough.ipynb` - Interactive development and exploration

## 🚀 **Running Tests**

### **Quick Start**
```bash
# From agentflow directory
python tests/run_tests.py                   # Run all tests
python tests/run_tests.py --core            # Core tests only
python tests/run_tests.py --api             # API tests only  
python tests/run_tests.py --examples        # Example walkthroughs only
```

### **Detailed Commands**
```bash
# Run specific test files
python -m pytest tests/core/test_knowledge_base_fundamentals.py -v
python -m pytest tests/api/test_api_comprehensive.py -v
python -m pytest tests/examples/agent_walkthrough_mock.py -v

# Run with specific options
python tests/run_tests.py --verbose         # Show detailed output
python tests/run_tests.py --core --verbose  # Core tests with details

# Run individual example tests directly
python tests/examples/agent_walkthrough_mock.py    # Mock walkthrough
python tests/examples/agent_walkthrough_real.py    # Real OpenAI walkthrough
```

### **Interactive Development**
```bash
# Start Jupyter for interactive testing
jupyter notebook tests/examples/agent_walkthrough.ipynb
jupyter notebook tests/core/test_knowledge_base_fundamentals.ipynb
```

## 🔧 **Prerequisites**

### **For Core Tests**
```bash
# Install dependencies
pip install -r config/requirements.txt
```

### **For API Tests**
```bash
# Start backend server
cd agentflow
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Verify server is running
curl http://localhost:8000/
```

### **For Real OpenAI Tests**
```bash
# Set OpenAI API key
export OPENAI_API_KEY="your-api-key-here"

# Or add to .env file
echo "OPENAI_API_KEY=your-api-key-here" >> .env
```

## 🎯 **Test Quality & Standards**

### **Test Organization**
- **Clear naming**: `test_<functionality>_<scenario>.py`
- **Logical grouping**: Related tests in same file
- **Comprehensive coverage**: All major code paths tested
- **Realistic scenarios**: Tests reflect real-world usage

### **Test Quality Standards**
- **Isolation**: Tests don't depend on each other
- **Reliability**: Tests pass consistently
- **Speed**: Fast feedback for development
- **Clarity**: Test purpose is obvious from name and structure

### **Enhanced Features**
- **Smart Error Detection**: Context-aware error categorization
- **Mock Service Integration**: Realistic mock responses
- **Performance Monitoring**: Execution time tracking
- **Comprehensive Validation**: Response quality and accuracy checking

## 📊 **Current Test Status**

### **✅ Production Ready**
Our test suite provides comprehensive validation of the AgentFlow framework:

**Core Tests**: Framework functionality validation
- Knowledge base operations
- Search and retrieval features
- Agent creation and configuration

**API Tests**: HTTP interface validation  
- Configuration endpoints
- **Consolidated API testing** covering all endpoints
- Request/response validation

**Examples**: End-to-end workflow validation
- **Mock Tests**: 26 comprehensive tests with intelligent mock services
- **Real Tests**: 22 comprehensive tests with actual OpenAI API integration
- Complete workflow demonstrations

### **🔧 Key Improvements Made**
1. **Consolidated API Testing**: Single comprehensive API test file
2. **Enhanced Mock Services**: Realistic responses and intelligent parameter handling
3. **Improved Error Handling**: Context-aware error detection and validation
4. **Better Organization**: Clear three-tier structure with logical grouping
5. **Comprehensive Documentation**: Clear guidance for developers and users

## 🛠️ **Development Workflow**

### **Adding New Tests**
1. **Core functionality**: Add to `tests/core/`
2. **API endpoints**: Add to `tests/api/test_api_comprehensive.py`
3. **Workflows**: Add to `tests/examples/agent_walkthrough_*.py`

### **Test Development Process**
1. Write test with clear, descriptive name
2. Ensure test is isolated and reliable
3. Add to appropriate test file
4. Update documentation if needed
5. Run full test suite to verify

### **Debugging Tests**
```bash
# Run single test with verbose output
python -m pytest tests/core/test_knowledge_base_fundamentals.py::test_specific_function -v -s

# Run with debugger
python -m pytest tests/core/test_knowledge_base_fundamentals.py --pdb

# Show test output
python -m pytest tests/api/test_api_comprehensive.py -v --tb=short
```

## 🔄 **Maintenance**

### **Regular Tasks**
- Run full test suite before releases
- Update tests when adding new features
- Keep mock services synchronized with real APIs
- Review and update documentation

### **Test Health Monitoring**
- Monitor test execution times
- Track test reliability (pass/fail rates)
- Update dependencies regularly
- Review and refactor slow or flaky tests

## 🎉 **Getting Started**

1. **Install dependencies**: `pip install -r config/requirements.txt`
2. **Run core tests**: `python tests/run_tests.py --core`
3. **Start backend server**: `python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload`
4. **Run API tests**: `python tests/run_tests.py --api`
5. **Set OpenAI key**: `export OPENAI_API_KEY="your-key"`
6. **Run examples**: `python tests/run_tests.py --examples`

The test suite is designed to provide fast feedback during development while ensuring comprehensive validation of the AgentFlow framework. 