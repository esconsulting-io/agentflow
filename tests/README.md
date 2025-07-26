# AgentFlow Test Suite

## 🚨 **CRITICAL TESTING PHILOSOPHY**

**The purpose of testing is to CATCH AND FIX REAL ERRORS, not to make tests pass.**

When tests fail, the correct response is to **FIX THE UNDERLYING ISSUE**, not to mock the test, reduce its scope, or make it easier to pass. This is especially critical for AI agent frameworks where silent failures can be catastrophic.

## 🎯 **Why We Need BOTH Mock AND Real Tests**

### **Mock Tests (Fast Feedback)**
- ✅ **Speed**: Run in seconds without external dependencies
- ✅ **Reliability**: Not affected by network issues or API limits
- ✅ **Development**: Enable rapid iteration and debugging
- ✅ **Unit Testing**: Validate framework mechanics in isolation
- ❌ **Limitation**: Cannot catch integration issues or real-world failures

### **Real Tests (Production Validation)**
- ✅ **Reality**: Test actual production conditions
- ✅ **Integration**: Catch issues that mocks cannot detect
- ✅ **Confidence**: Prove the system actually works
- ✅ **Truth**: Expose real bugs that need fixing
- ❌ **Limitation**: Slower, requires external services, can fail due to network/API issues

## 🏗️ **Test Architecture**

### 🔧 **Tool Sharing & Agent Registration Tests**

**Production-Grade Tool Sharing System**:
- ✅ **Global Tool Registry**: Shared tool instances across agents (76/76 core tests pass)
- ✅ **Tool Deduplication**: No duplicate tool instances or UUIDs 
- ✅ **Agent Auto-Discovery**: `@sub_agent` decorator automatic registration (7/7 Salesforce tests pass)
- ✅ **Test Isolation**: Proper cleanup and state management between test runs
- ✅ **Agent Targeting**: Tools correctly target specific agents using `agent="AgentName"`
- ✅ **Memory Efficiency**: Shared tool instances reduce memory footprint
- ✅ **Thread Safety**: All registry operations are thread-safe with proper locking

**Integration Test Coverage**:
- ✅ **SalesforceAgent Registration**: Automatic sub-agent discovery and registration
- ✅ **Tool Assignment**: Targeted tools properly assigned to correct agents
- ✅ **Master Agent Delegation**: Sub-agent calls through master agent work correctly
- ✅ **Global Registry**: Tools accessible via global registry for API endpoints
- ✅ **Production Startup**: Real server startup without duplicate tool warnings

### 📎 **File Attachment Test Coverage**

The file attachment system has comprehensive test coverage across multiple layers:

**Core Functionality Tests (`core/test_file_attachments.py`)**:
- ✅ File type detection and validation
- ✅ Content parsing for all supported formats (.txt, .json, .csv, .pdf, .docx, .xlsx, images)
- ✅ Token estimation accuracy
- ✅ Summary generation
- ✅ Metadata extraction and storage
- ✅ Error handling (malformed files, empty files, binary content)
- ✅ Performance testing (large files, concurrent processing)
- ✅ File management tools (search_files, read_file)

**API Integration Tests (`api/test_attachments_api.py`)**:
- ✅ File upload endpoints (single/multiple files)
- ✅ File management operations (list, get, update, delete)
- ✅ Chat integration with attachments
- ✅ Security and file type restrictions
- ✅ Error handling and validation
- ✅ Performance with large files and concurrent operations
- ✅ File search and filtering capabilities

**Test File Coverage**: txt, json, csv, pdf, docx, xlsx, jpg, jpeg, png, webp

**Universal Attachments API Tests (`api/test_universal_attachments_api.py`)**:
- ✅ Universal file upload (no agent requirement)
- ✅ Universal file listing and retrieval  
- ✅ Universal file operations (details, content, delete, download)
- ✅ Error handling and validation for universal endpoints
- ✅ Chat integration with universal attachments
- ✅ Backward compatibility with agent-specific endpoints
- ✅ Universal file management (search, filter, cleanup)

**Test Coverage**: All supported file types work with both agent-specific and universal endpoints

### 🎨 **Vision Capabilities Test Coverage**

The vision system has comprehensive test coverage for image processing and OpenAI vision model integration:

**Core Vision Tests (`core/test_vision_functionality.py`)**:
- ✅ **Vision Model Detection**: Test which models support vision vs text-only
- ✅ **Image Processing**: Base64 encoding, MIME types, size detection
- ✅ **Detail Level Logic**: Auto, low, high detail determination
- ✅ **Message Formatting**: OpenAI-compatible vision message creation
- ✅ **URL Support**: Image URLs in addition to file uploads  
- ✅ **Mixed Content**: Images + text documents in same request
- ✅ **Auto Model Selection**: Automatic switch to vision models
- ✅ **Fallback Behavior**: Graceful degradation for non-vision models
- ✅ **Integration Testing**: End-to-end vision workflow validation

**Vision Test Classes**:
- `TestVisionModelDetection` - Model capability detection
- `TestImageUtils` - Image processing utilities  
- `TestVisionMessageFormatter` - Message creation and formatting
- `TestVisionIntegration` - End-to-end integration scenarios
- `TestVisionEndpointIntegration` - API endpoint vision handling

**Test Coverage**: JPG, JPEG, PNG, WebP, GIF images with file uploads and URLs

**Usage**:
```bash
# Run all vision tests
python3 -m pytest tests/core/test_vision_functionality.py -v

# Run specific test class
python3 -m pytest tests/core/test_vision_functionality.py::TestVisionModelDetection -v

# Run with coverage report
python3 -m pytest tests/core/test_vision_functionality.py --cov=framework.vision

# Test vision endpoint integration
python3 -m pytest tests/core/test_vision_functionality.py::TestVisionEndpointIntegration -v
```

### 🔍 **Multi-Knowledge Base Test Coverage**

The multi-KB system has specialized testing to ensure retrieval works across multiple knowledge bases:

**Centralized Multi-KB Test Runner (`multi_kb_test_runner.py`)**:
- ✅ **Comprehensive Testing** - Full multi-KB search functionality validation
- ✅ **Quick Testing** - Critical multi-KB tests for rapid feedback
- ✅ **Retrieval Tool Testing** - Ensures search across ALL registered KBs
- ✅ **Integration Testing** - Multi-KB with agent execution pipeline
- ✅ **Specialized Scenarios** - Specific multi-KB use cases and edge cases

**Core Multi-KB Tests (`core/test_multi_kb_*.py`)**:
- ✅ Multi-KB search functionality
- ✅ Multi-KB retrieval integration
- ✅ Cross-KB search validation
- ✅ Knowledge base registration and discovery

**Usage**:
```bash
# Run comprehensive multi-KB tests
python3 tests/multi_kb_test_runner.py

# Run quick multi-KB tests (critical only)
python3 tests/multi_kb_test_runner.py --quick

# Run with verbose output
python3 tests/multi_kb_test_runner.py --verbose

# Via main test runner
python3 tests/run_tests.py --multi-kb-runner
python3 tests/run_tests.py --multi-kb-quick
```

```
tests/
├── 🧪 MOCK TESTS (Fast Development Feedback)
├── test_integration_mock.py            # Framework mechanics with mocks (~20s)
├── test_salesforce_integration.py      # Sub-agent delegation with mocks (~15s)
├── core/
│   ├── test_knowledge_base_fundamentals.py  # KB operations with mocks (~30s)
│   ├── test_search_features.py         # Search features with mocks (~30s)
│   ├── test_file_attachments.py        # File attachment core functionality with mocks (~20s)
│   └── test_vision_functionality.py    # Vision capabilities and image processing (~25s)
├── 
├── 🔥 REAL TESTS (Production Validation - CRITICAL!)
├── test_real_end_to_end.py             # Complete real workflows (REQUIRES: API key + server)
├── test_real_llm_integration.py        # Real OpenAI service validation (REQUIRES: API key)
├── test_integration_openai.py          # Real OpenAI integration (FIXED to use real services)
├── test_production_readiness.py        # Real production validation (REQUIRES: API key)
├── 
├── 🌐 SERVER TESTS (HTTP Interface Validation)
├── api/test_api_comprehensive.py       # All HTTP endpoints (REQUIRES: running server)
├── api/test_attachments_api.py         # File attachment API endpoints (REQUIRES: running server)
├── integration/test_knowledge_base_search_integration.py  # Real KB search (REQUIRES: server)
├── 
├── 🔍 SPECIALIZED TEST RUNNERS
├── multi_kb_test_runner.py             # Multi-KB comprehensive test suite (REQUIRES: server + KBs)
├── 
├── 🛠️ UTILITIES & SUPPORT
├── conftest.py                         # Pytest configuration and fixtures
├── utils/                              # Test utilities and mock services
├── run_tests.py                        # Centralized test runner
└── README.md                           # This file
```

## 🚀 **Running Tests**

### **Quick Development Feedback (Mock Tests)**
```bash
# Fast mock tests for development
python3 tests/test_integration_mock.py                    # ~20s
python3 tests/core/test_knowledge_base_fundamentals.py    # ~30s
python3 tests/core/test_search_features.py               # ~30s
python3 tests/core/test_model_validation.py              # ~32s
python3 -m pytest tests/core/test_vision_functionality.py # ~25s
python3 -m pytest tests/test_salesforce_integration.py   # ~15s
```

### **Production Validation (Real Tests) - CRITICAL!**
```bash
# Set OpenAI API key (REQUIRED for real tests)
export OPENAI_API_KEY="your-api-key-here"

# Start server (REQUIRED for server tests)
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Run REAL tests that catch REAL problems
python3 tests/test_real_end_to_end.py                    # Complete workflows
python3 tests/test_real_llm_integration.py               # Direct OpenAI validation
python3 tests/test_integration_openai.py                 # Real OpenAI integration
python3 tests/test_production_readiness.py               # Production validation
python3 tests/api/test_api_comprehensive.py              # HTTP endpoints
python3 tests/api/test_universal_attachments_api.py      # Universal attachments
```

### **Comprehensive Test Suite**
```bash
# Run ALL tests (mock + real + server)
python3 tests/run_tests.py --all

# Run by category
python3 tests/run_tests.py --mock        # Mock tests only
python3 tests/run_tests.py --real        # Real tests only (NEW)
python3 tests/run_tests.py --api         # Server tests only
python3 tests/run_tests.py --universal-attachments-api  # Universal attachments

# Run specific critical tests
python3 tests/run_tests.py --capability-override  # Capability override + retrieval flow
python3 tests/run_tests.py --model-validation    # Model validation tests
```

## 🧪 **Test Categories Explained**

### 1. **Mock Tests** - Fast Development Feedback

**Purpose**: Validate framework mechanics without external dependencies

#### `test_integration_mock.py`
- **What**: Comprehensive framework functionality testing
- **Uses**: Mock LLM services, no external calls
- **Speed**: ~20 seconds
- **Dependencies**: None
- **Catches**: Framework bugs, event handling issues, decorator problems

#### `core/test_*.py`
- **What**: Knowledge base and search functionality
- **Uses**: Mock services for fast testing
- **Speed**: ~30 seconds each
- **Dependencies**: None
- **Catches**: Core component bugs, search algorithm issues

#### `core/test_model_validation.py` ⭐ **NEW**
- **What**: Model validation functionality for request models
- **Uses**: Direct model validation testing, no external calls
- **Speed**: ~32 seconds (18 comprehensive tests)
- **Dependencies**: None
- **Catches**: Invalid model acceptance, missing validation, poor error messages
- **Coverage**: SupportedModel enum, AgentRequest validation, BaseAgentRequest validation, edge cases

#### `test_salesforce_integration.py`
- **What**: Sub-agent delegation mechanics
- **Uses**: Mock services, tests framework patterns
- **Speed**: ~15 seconds
- **Dependencies**: None
- **Catches**: Sub-agent registration issues, delegation bugs

### 2. **Real Tests** - Production Validation (CRITICAL!)

**Purpose**: Validate the system works with REAL services in REAL conditions

#### `test_real_end_to_end.py` ⭐ **NEW & CRITICAL**
- **What**: Complete end-to-end workflows with real services
- **Uses**: Real OpenAI API, real server, real workflows
- **Speed**: ~2-3 minutes
- **Dependencies**: OPENAI_API_KEY, running server
- **Catches**: Real integration issues, production failures, workflow problems

#### `test_real_llm_integration.py` ⭐ **NEW & CRITICAL**
- **What**: Direct OpenAI service validation
- **Uses**: Real OpenAI API calls, validates no mocks present
- **Speed**: ~1 minute
- **Dependencies**: OPENAI_API_KEY
- **Catches**: LLM service configuration issues, API connectivity problems

#### `test_integration_openai.py` ⭐ **FIXED**
- **What**: Real OpenAI integration (was previously using mocks!)
- **Uses**: NOW uses real OpenAI services (FIXED)
- **Speed**: ~2-3 minutes
- **Dependencies**: OPENAI_API_KEY
- **Catches**: Real OpenAI integration issues

#### `test_production_readiness.py` ⭐ **ENHANCED**
- **What**: Production readiness validation
- **Uses**: Real services when available, enhanced validation
- **Speed**: ~35 seconds
- **Dependencies**: OPENAI_API_KEY (optional but recommended)
- **Catches**: Production deployment issues

### 3. **Server Tests** - HTTP Interface Validation

**Purpose**: Validate HTTP endpoints work correctly

#### `api/test_api_comprehensive.py`
- **What**: All HTTP endpoints (38 endpoints)
- **Uses**: Real HTTP requests to running server
- **Speed**: ~20 seconds
- **Dependencies**: Running server on localhost:8000
- **Catches**: API bugs, endpoint failures, HTTP interface issues

#### `api/test_capability_override_retrieval.py` ⭐ **NEW & CRITICAL**
- **What**: End-to-end capability override + retrieval flow validation
- **Uses**: Real HTTP requests with capability overrides, KB validation
- **Speed**: ~1 minute
- **Dependencies**: Running server with loaded knowledge bases
- **Catches**: Capability override failures, KB loading issues, retrieval flow problems

## 🚨 **When Tests Fail - DO NOT MOCK!**

### **❌ WRONG Response to Test Failures:**
```bash
# DON'T DO THIS:
# - Convert real tests to use mocks
# - Reduce test scope to make them pass
# - Skip failing tests
# - Add try/catch to hide failures
# - Mock the APIs when they fail
```

### **✅ CORRECT Response to Test Failures:**
```bash
# DO THIS:
# 1. Investigate the root cause
# 2. Fix the underlying issue in the framework
# 3. Ensure tests pass with REAL functionality
# 4. Add more tests if gaps are discovered
```

### **Example: Real Test Failure Analysis**
```
❌ test_real_agent_conversation FAILED: Unexpected response from OpenAI

WRONG FIX: Mock the OpenAI response
RIGHT FIX: Investigate why OpenAI gave unexpected response:
  - Is the prompt malformed?
  - Are we hitting rate limits?
  - Is there a bug in request formatting?
  - Are we handling OpenAI's safety filters correctly?
```

## 🎯 **Test Requirements by Type**

### **Mock Tests Requirements**
- ✅ No external dependencies
- ✅ Fast execution (< 1 minute)
- ✅ Deterministic results
- ✅ Test framework mechanics

### **Real Tests Requirements**
- ✅ OPENAI_API_KEY environment variable
- ✅ Network connectivity to OpenAI
- ✅ Running server (for some tests)
- ✅ Sufficient API quota/credits
- ✅ **MUST be allowed to fail when things are broken**

### **Server Tests Requirements**
- ✅ Backend server running on localhost:8000
- ✅ All application dependencies loaded
- ✅ Proper agent and tool registration

## 📊 **Current Test Status**

| Test Category | Status | Count | Speed | Dependencies | Purpose |
|---------------|---------|--------|--------|--------------|---------|
| **Mock Tests** | ✅ Stable | 60+ | ~2min | None | Framework validation |
| **Real Tests** | ⚡ **ENHANCED** | 20+ | ~5min | API key + Server | Production validation |
| **Server Tests** | ✅ Stable | 38 endpoints | ~30s | Running server | HTTP interface |

### **Recent Critical Improvements**
- ✅ Added `test_real_end_to_end.py` - Complete real workflow validation
- ✅ Added `test_real_llm_integration.py` - Direct OpenAI validation
- ✅ **FIXED** `test_integration_openai.py` - Now uses real services (was broken!)
- ✅ Enhanced all real tests with strict mock detection
- ✅ Added comprehensive real test coverage

## 🚀 **NEW: Comprehensive Test Runner** ⭐

We now have an **advanced, parallelized test runner** that provides enhanced progress feedback, intelligent categorization, and detailed analytics:

### **Quick Usage**
```bash
# Fast development feedback (80s, 100% parallel)
python3 tests/run_comprehensive_tests.py --categories unit core --speeds fast --no-server

# Pre-commit validation (~3-5min)
python3 tests/run_comprehensive_tests.py --speeds fast medium --no-api-key

# Full production validation (~6-8min)
python3 tests/run_comprehensive_tests.py
```

### **Key Benefits**
- ✅ **3.6x Faster**: Smart parallel execution for independent tests  
- ✅ **Real-time Progress**: Visual indicators and timing for each test
- ✅ **Intelligent Filtering**: By category, speed, and dependencies
- ✅ **Comprehensive Analytics**: Performance metrics and failure analysis
- ✅ **Production Ready**: 201 tests with 100% core test reliability

📖 **[Complete Documentation](COMPREHENSIVE_TEST_RUNNER.md)**

## 🛠️ **Development Workflow**

### **Daily Development**
```bash
# 1. Quick feedback during development (NEW - much faster!)
python3 tests/run_comprehensive_tests.py --categories unit --speeds fast

# 2. Validate specific components (LEGACY - still works)
python3 tests/core/test_knowledge_base_fundamentals.py
```

### **Before Committing Code**
```bash
# 1. Run mock tests first (fast feedback)
python3 tests/run_tests.py --mock

# 2. Run real tests (CRITICAL - catches real issues)
export OPENAI_API_KEY="your-key"
python3 tests/run_tests.py --real

# 3. Test server functionality
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload &
python3 tests/run_tests.py --api
```

### **Before Production Deployment**
```bash
# Run EVERYTHING - no exceptions
python3 tests/run_tests.py --all

# Expected: ALL tests pass, including real tests
# If ANY real tests fail: STOP and fix the issues
```

## 🎉 **Success Criteria**

### **Development Success** (Mock tests pass)
- ✅ Framework mechanics work correctly
- ✅ Components integrate properly
- ✅ No obvious bugs in core functionality

### **Production Readiness** (Real tests pass)
- ✅ System works with real OpenAI API
- ✅ Complete workflows function correctly
- ✅ HTTP endpoints respond properly
- ✅ No integration issues detected
- ✅ **MOST IMPORTANT**: Real functionality confirmed working

## 📋 **Adding New Tests**

### **Mock Tests** (Framework Development)
```python
# Add to test_integration_mock.py or core/ directory
def test_new_framework_feature():
    # Use TestServiceFactory.setup_test_environment()
    # Test framework mechanics with mocks
    pass
```

### **Real Tests** (Production Validation)
```python
# Add to test_real_end_to_end.py or create new real test file
async def test_new_real_feature():
    # NO TestServiceFactory calls!
    # Use real services only
    # Validate with ensure_no_mocks_present()
    pass
```

### **Server Tests** (HTTP Interface)
```python
# Add to api/test_api_comprehensive.py
def test_new_endpoint():
    # Make real HTTP requests
    # Validate responses
    pass
```

## 🔥 **REMEMBER: Testing is About Finding and Fixing Real Problems**

- **Mock tests** catch framework issues quickly
- **Real tests** catch production issues definitively  
- **Server tests** catch HTTP interface issues completely

**When ANY test fails, especially real tests, your job is to FIX THE ISSUE, not fix the test.**

## 🔄 **Recent Updates & Improvements**

### **UUID-Based Registry Migration (2025-01-16)**
- ✅ **Migrated to UUID-based agent registry** for consistent API access
- ✅ **Fixed critical 500 → 404 error handling** in `/agent/{id}/tools` endpoint
- ✅ **Enhanced API tests** with UUID validation and error handling verification
- ✅ **Dual registry support** during transition (old name-based + new UUID-based)
- ✅ **Sub-agent registration fix** ensuring all agents properly register in both systems

### **New Test Coverage Added**
- 🧪 **UUID-based agent registration validation** - verifies proper UUID format and accessibility
- 🧪 **Agent access by UUID verification** - ensures all registered agents accessible via UUID
- 🧪 **Invalid agent ID error handling** - tests proper 404 responses for missing agents
- 🧪 **Tools endpoint validation** - specific test for the bug that was causing 500 errors
- 🧪 **Sub-agents endpoint validation** - comprehensive error handling for sub-agent access
- 🧪 **Model validation tests** ⭐ **NEW** - comprehensive validation for supported models (18 tests)

### **Model Validation Implementation (2025-01-16)**
- ✅ **SupportedModel enum** with all valid OpenAI models (gpt-4o, gpt-4o-mini, o3, o4-mini, etc.)
- ✅ **Request model validation** for both AgentRequest and BaseAgentRequest classes
- ✅ **Automatic rejection** of Claude/Anthropic models (backend only supports OpenAI)
- ✅ **Comprehensive error messages** listing all supported models
- ✅ **API endpoint validation** ensures invalid models return 422 errors
- ✅ **Edge case coverage** including empty strings, whitespace, case sensitivity
- ✅ **Test runner integration** with `--model-validation` flag

### **Bug Fix Details**
**Issue**: Frontend receiving 500 Internal Server Error when accessing tools for invalid agent ID
**Root Cause**: `list_tools` endpoint incorrectly wrapping HTTPException (404) as 500 error
**Solution**: Updated error handling to properly re-raise HTTPException without wrapping
**Result**: Invalid agent IDs now return proper 404 Not Found with clear error messages

**Test Validation**: All 41 API requests in comprehensive test suite now pass with 100% success rate

---

**Last Updated**: 2025-01-16
**Test Philosophy**: Catch and fix real errors, never hide them
**Status**: ✅ Both mock and real tests operational - UUID registry migration complete 