# AgentFlow Test Suite

A comprehensive, production-ready test suite for the AgentFlow framework that validates actual functionality, not just superficial test completion.

## 🎯 **Testing Philosophy**

Our testing approach prioritizes **real functionality validation** over superficial test passing:

- **🔍 Rigorous Validation**: Tests validate actual business logic and framework functionality
- **🚫 False Positive Detection**: Tests fail when functionality is broken and pass when it works
- **⚡ Performance Optimized**: Fast feedback loops for development while maintaining quality
- **🏭 Production Ready**: Comprehensive validation that the framework is ready for production use

## 🏗️ **Test Structure** 

```
tests/
├── README.md                           # This comprehensive testing guide
├── 
├── 🧪 CORE TEST SUITE
├── test_integration_openai.py          # OpenAI integration tests (8 tests, ~2min)
├── test_integration_mock.py            # Mock service integration tests (~20s)
├── test_salesforce_integration.py      # Salesforce sub-agent delegation tests (7 tests, ~15s)
├── test_production_readiness.py        # Production readiness validation (7 checks)
├── run_tests.py                        # Centralized test runner
├── 
├── 🌐 API & FRAMEWORK TESTS  
├── api/
│   └── test_api_comprehensive.py       # Complete API endpoint validation (38 requests)
├── core/
│   ├── test_knowledge_base_fundamentals.py  # Knowledge base core functionality (18 tests)
│   └── test_search_features.py         # Search and retrieval features
├── integration/
│   └── test_knowledge_base_search_integration.py  # End-to-end KB search validation
├── 
├── 🛠️ UTILITIES & SUPPORT
├── conftest.py                         # Shared pytest configuration and fixtures
├── utils/                              # Test utilities and helpers
├── fixtures/                           # Test data and sample files
├── 
└── 📦 ARCHIVE
    └── archive/                        # Archived/legacy test files
```

## 🚀 **Quick Start**

### **Production Readiness Check** (Recommended)
```bash
# Complete production readiness validation
python3 tests/test_production_readiness.py

# Expected output: "🟢 FRAMEWORK READY FOR PRODUCTION"
```

### **Core Integration Tests**
```bash
# Fast OpenAI integration tests (~2 minutes)
python3 tests/test_integration_openai.py

# Mock integration tests (~20 seconds)  
python3 tests/test_integration_mock.py

# Salesforce sub-agent delegation tests (~15 seconds)
python3 -m pytest tests/test_salesforce_integration.py -v
```

### **API Tests** (Requires running server)
```bash
# Start server first
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Then run API tests
python3 tests/api/test_api_comprehensive.py
```

### **Core Framework Tests**
```bash
# Knowledge base functionality
python3 tests/core/test_knowledge_base_fundamentals.py

# Search features
python3 tests/core/test_search_features.py
```

## 🧪 **Test Categories**

### 1. **🎯 Production Readiness Tests** (`test_production_readiness.py`)
**Purpose**: Validate the framework is production-ready with actual functionality checks

- **✅ Framework Health**: Core components working correctly
- **✅ Business Logic**: Mathematical operations produce correct results  
- **✅ Tool Calling**: Tools are invoked and execute properly
- **✅ Error Handling**: Errors are handled gracefully
- **✅ Performance**: Response times within acceptable limits
- **✅ Integration**: Multiple tools work together
- **✅ Production Scenarios**: Real-world usage patterns work

**Speed**: ~35 seconds | **Dependencies**: OpenAI API key

### 2. **⚡ Integration Tests**

#### **OpenAI Integration** (`test_integration_openai.py`)
**Purpose**: Fast, comprehensive validation with real OpenAI API

- **8 focused tests** covering core functionality
- **Optimized for speed**: ~2 minutes execution time
- **Real API validation**: Actual OpenAI function calling and responses
- **Business logic validation**: Mathematical operations, tool calling, streaming

**Speed**: ~2 minutes | **Dependencies**: OpenAI API key

#### **Mock Integration** (`test_integration_mock.py`)  
**Purpose**: Comprehensive testing without external dependencies

- **Comprehensive tests** with intelligent mock services
- **No external dependencies**: Runs without OpenAI API
- **Enhanced validation**: Detects framework issues masked by mock responses
- **Complete coverage**: All framework components and scenarios

**Speed**: ~20 seconds | **Dependencies**: None

#### **Salesforce Integration** (`test_salesforce_integration.py`)
**Purpose**: Critical Salesforce sub-agent delegation testing

- **7 comprehensive tests** covering sub-agent delegation functionality
- **Parameter validation**: Tests correct and incorrect parameter handling
- **End-to-end delegation**: MasterAgent → SalesforceAgent → Salesforce tools
- **ID-based deduplication**: Validates tool uniqueness by ID instead of name
- **Real vs mock comparison**: Tests both direct calls and delegation
- **Regression prevention**: Catches delegation issues that broke previously

**Speed**: ~15 seconds | **Dependencies**: Framework only (Salesforce credentials optional)

### 3. **🌐 API Tests** (`api/test_api_comprehensive.py`)
**Purpose**: HTTP interface and endpoint validation

- **Complete API Coverage**: All 38 REST endpoints validated
- **Request/Response Validation**: Proper HTTP status codes and payloads
- **Error Handling**: Invalid requests handled correctly
- **Performance**: Response times within limits
- **100% Success Rate**: All endpoints working correctly

**Speed**: ~20 seconds | **Dependencies**: Backend server running

### 4. **🔧 Core Framework Tests** (`core/`)
**Purpose**: Framework components in isolation

- **Knowledge Base**: CRUD operations, search, retrieval (18 tests)
- **Search Features**: All search types and advanced features
- **No External Dependencies**: Pure framework testing

**Speed**: <30 seconds | **Dependencies**: Framework only

### 5. **🔗 Integration Tests** (`integration/`)
**Purpose**: End-to-end workflow validation

- **Knowledge Base Search**: Complete search pipeline including reranking
- **Real Functionality**: Tests actual search quality and results

**Speed**: <10 seconds | **Dependencies**: Framework only

## 🔧 **Prerequisites**

### **Basic Setup**
```bash
# Install dependencies
pip install -r config/requirements.txt

# Verify framework installation
python3 -c "from framework.agents.agent import Agent; print('✅ Framework ready')"
```

### **For OpenAI Tests**
```bash
# Set OpenAI API key
export OPENAI_API_KEY="your-api-key-here"

# Or add to .env file
echo "OPENAI_API_KEY=your-api-key-here" >> .env

# Verify API access
python3 tests/test_production_readiness.py
```

### **For API Tests**
```bash
# Start backend server
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Verify server is running
curl http://localhost:8000/
```

## 📊 **Test Status & Results**

### **✅ Current Status: PRODUCTION READY**

Our comprehensive test suite validates that AgentFlow is ready for production use:

| Test Category | Status | Tests | Duration | Coverage |
|---------------|--------|--------|----------|----------|
| **Production Readiness** | ✅ PASS | 7 checks | ~35s | Critical functionality |
| **OpenAI Integration** | ✅ PASS | 8 tests | ~2min | Real API integration |
| **Mock Integration** | ✅ PASS | Multiple | ~20s | Complete framework |
| **Salesforce Integration** | ✅ PASS | 7 tests | ~15s | Sub-agent delegation |
| **API Endpoints** | ✅ PASS | 38 requests | ~20s | HTTP interface |
| **Core Framework** | ✅ PASS | 18+ tests | <30s | Framework components |

### **🎯 Test Quality Features**

- **Rigorous Validation**: Tests validate actual functionality, not just completion
- **Truth-Telling Tests**: Tests fail when functionality is broken
- **Business Logic Checking**: Mathematical operations validated for correctness
- **Framework Health Monitoring**: Core component status validation
- **Performance Tracking**: Response time and execution monitoring
- **Environment Validation**: Tests check for required services and configurations

## 🛠️ **Development Workflow**

### **Enhanced Test Runner Features**
The test runner now provides comprehensive failure analysis and debugging capabilities:

#### **Detailed Failure Reporting**
```bash
# Run tests with enhanced error reporting
python3 tests/run_tests.py --api --verbose

# Output includes:
# - Exact test method and file that failed
# - Specific error messages and status codes
# - Duration and performance metrics
# - Instructions for rerunning failed tests
```

#### **Individual Test Rerun Capability**
```bash
# Rerun specific failed tests
python3 tests/run_tests.py --api            # API endpoint tests only
python3 tests/run_tests.py --salesforce     # Salesforce integration only
python3 tests/run_tests.py --api --salesforce  # Multiple specific categories

# The runner automatically provides rerun commands for failed tests
```

#### **Test Isolation & Cleanup**
- **Automatic Cleanup**: All tests now properly clean up after themselves
- **No State Interference**: Tests run independently without affecting each other
- **Unique Identifiers**: Tests use timestamps to avoid naming conflicts
- **Registry Management**: Agent and service registries are properly cleared between tests

### **Test Runner Options**
```bash
# Run specific test categories
python3 tests/run_tests.py --production      # Production readiness only
python3 tests/run_tests.py --mock           # Mock integration tests
python3 tests/run_tests.py --openai         # OpenAI integration tests  
python3 tests/run_tests.py --salesforce     # Salesforce delegation tests
python3 tests/run_tests.py --api            # API endpoint tests
python3 tests/run_tests.py --core           # Knowledge base fundamentals
python3 tests/run_tests.py --search         # Search features tests
python3 tests/run_tests.py --kb             # Knowledge base integration
python3 tests/run_tests.py --all            # All test categories

# Enhanced options
python3 tests/run_tests.py --verbose        # Detailed output
python3 tests/run_tests.py --save-results   # Save results to JSON file
```

### **Daily Development**
```bash
# Quick validation during development
python3 tests/test_integration_mock.py        # Fast feedback (~20s)

# Validate with real API before commits  
python3 tests/test_production_readiness.py    # Production check (~35s)

# Test specific functionality
python3 tests/run_tests.py --api            # API validation (~20s)
```

### **Pre-Deployment Validation**
```bash
# Complete validation suite
python3 tests/run_tests.py --all              # All tests (~3min)

# Expected: All tests passing with detailed summary
```

### **Debugging Failed Tests**
When tests fail, the enhanced runner provides:

1. **Exact Failure Location**: File, test method, and line number
2. **Detailed Error Information**: Status codes, error messages, and context
3. **Rerun Instructions**: Specific commands to rerun only the failed tests
4. **Performance Metrics**: Duration and timing information

Example failure output:
```
🔍 DETAILED FAILURE ANALYSIS
================================================================================
1. API Endpoint Tests
   Category: api
   Command: python3 tests/api/test_api_comprehensive.py
   Exit Code: 1
   Duration: 19.7s
   Specific Failures:
      1. POST /agents -> 500 (7ms)
         Expected: Success (200)
         Actual: Status 500

🔄 TO RERUN FAILED TESTS:
================================================================================
   python tests/run_tests.py --api
```

### **Adding New Tests**
1. **Framework functionality**: Add to `core/` directory
2. **API endpoints**: Add to `api/test_api_comprehensive.py`
3. **Integration scenarios**: Add to appropriate integration test file
4. **Production checks**: Add to `test_production_readiness.py`

**Important**: All new tests must include proper cleanup logic to prevent interference with other tests.

## 📈 **Performance & Optimization**

### **Test Execution Times**
- **Production Readiness**: 35 seconds (7 critical checks)
- **OpenAI Integration**: 2 minutes (8 comprehensive tests)  
- **Mock Integration**: 20 seconds (comprehensive framework tests)
- **Salesforce Integration**: 15 seconds (7 delegation tests)
- **API Tests**: 20 seconds (38 endpoint requests)
- **Core Tests**: <30 seconds (framework components)

### **Optimization Features**
- **Parallel Execution**: Multiple tests run concurrently where possible
- **Smart Timeouts**: Appropriate timeouts for different test types
- **Environment Detection**: Tests adapt based on available services
- **Fast Feedback**: Core tests provide quick validation during development

## 🎉 **Success Criteria**

When all tests pass, you can be confident that:
- ✅ Framework is working correctly
- ✅ All APIs are responding properly  
- ✅ Business logic is functioning
- ✅ Error handling is robust
- ✅ Performance is acceptable
- ✅ Integration between components works

**The test suite serves its proper purpose: telling us whether the AgentFlow codebase is actually working and ready for production use.**

---

**Last Updated**: Current  
**Test Suite Status**: ✅ PRODUCTION READY 