# Comprehensive Test Runner

An advanced, parallelized test runner that provides enhanced progress feedback, intelligent categorization, and detailed analytics for the entire AgentFlow test suite.

## 🚀 Features

### **Enhanced Progress Tracking**
- ✅ Real-time progress updates with visual indicators
- ✅ Parallel execution progress for independent tests
- ✅ Sequential execution progress for dependent tests
- ✅ Time-based progress dots for slow tests
- ✅ Individual test timing and status

### **Intelligent Test Organization**
- ✅ **Categories**: `unit`, `core`, `integration`, `api`, `real`, `e2e`
- ✅ **Speed Classifications**: `fast`, `medium`, `slow`, `very_slow`
- ✅ **Dependency Awareness**: Server requirements, API key requirements
- ✅ **Smart Parallel Execution**: Safe tests in parallel, others sequential

### **Comprehensive Analytics**
- ✅ **Overall Statistics**: Pass rate, timing, success metrics
- ✅ **Category Breakdown**: Performance by test type
- ✅ **Speed Analysis**: Average duration by speed classification
- ✅ **Performance Summary**: Slowest tests identification
- ✅ **Detailed Failure Reports**: Context and error information

### **Flexible Filtering**
- ✅ Filter by categories, speeds, dependencies
- ✅ Exclude server-dependent or API-dependent tests
- ✅ Custom parallel worker configuration

## 📋 Usage

### **Basic Usage**
```bash
# Run all tests with default settings
python3 tests/run_comprehensive_tests.py

# Run with help to see all options
python3 tests/run_comprehensive_tests.py --help
```

### **Category Filtering**
```bash
# Run only unit tests (fast, isolated)
python3 tests/run_comprehensive_tests.py --categories unit

# Run core framework tests
python3 tests/run_comprehensive_tests.py --categories core

# Run integration tests
python3 tests/run_comprehensive_tests.py --categories integration

# Run API endpoint tests (requires server)
python3 tests/run_comprehensive_tests.py --categories api

# Run real/E2E tests (requires API keys)
python3 tests/run_comprehensive_tests.py --categories real

# Multiple categories
python3 tests/run_comprehensive_tests.py --categories unit core
```

### **Speed Filtering**
```bash
# Run only fast tests (< 30s each)
python3 tests/run_comprehensive_tests.py --speeds fast

# Run fast and medium tests
python3 tests/run_comprehensive_tests.py --speeds fast medium

# Run only slow tests for deep validation
python3 tests/run_comprehensive_tests.py --speeds slow
```

### **Dependency Filtering**
```bash
# Run tests that don't require a server
python3 tests/run_comprehensive_tests.py --no-server

# Run tests that don't require API keys
python3 tests/run_comprehensive_tests.py --no-api-key

# Run offline-only tests
python3 tests/run_comprehensive_tests.py --no-server --no-api-key
```

### **Performance Tuning**
```bash
# Increase parallel workers for faster execution
python3 tests/run_comprehensive_tests.py --workers 5

# Conservative parallelization
python3 tests/run_comprehensive_tests.py --workers 2
```

### **Common Use Cases**

#### **Quick Development Feedback**
```bash
# Fast feedback loop during development
python3 tests/run_comprehensive_tests.py --categories unit --speeds fast
```

#### **Core Framework Validation**
```bash
# Validate core framework without external dependencies
python3 tests/run_comprehensive_tests.py --categories unit core --no-server --no-api-key
```

#### **Pre-Commit Testing**
```bash
# Fast pre-commit checks
python3 tests/run_comprehensive_tests.py --speeds fast medium --no-api-key
```

#### **Full Integration Testing**
```bash
# Complete validation (requires server and API keys)
python3 tests/run_comprehensive_tests.py
```

#### **Performance Testing**
```bash
# Focus on performance-sensitive tests
python3 tests/run_comprehensive_tests.py --categories integration real --speeds slow
```

## 📊 Test Categories Explained

### **Unit Tests** (`unit`)
- **Purpose**: Fast, isolated component testing
- **Dependencies**: None (fully mocked)
- **Speed**: Fast (< 60s)
- **Examples**: Agent core, tool registration, endpoint models

### **Core Tests** (`core`)
- **Purpose**: Framework functionality validation
- **Dependencies**: Minimal (some mock services)
- **Speed**: Fast to Slow (5s - 90s)
- **Examples**: JSON serialization, knowledge base operations, file attachments

### **Integration Tests** (`integration`)
- **Purpose**: Component interaction validation
- **Dependencies**: Mock services, no external APIs
- **Speed**: Medium to Slow (45s - 90s)
- **Examples**: Mock integration suite, Salesforce integration, KB search flows

### **API Tests** (`api`)
- **Purpose**: HTTP endpoint validation
- **Dependencies**: Running server required
- **Speed**: Medium (45s - 60s)
- **Examples**: Attachment APIs, capability overrides, cancellation endpoints

### **Real Tests** (`real`)
- **Purpose**: External service integration
- **Dependencies**: API keys, live services
- **Speed**: Slow (60s - 120s)
- **Examples**: OpenAI integration, real LLM calls

## ⚡ Speed Classifications

| Speed | Duration | Parallel Safe | Description |
|-------|----------|---------------|-------------|
| `fast` | < 30s | ✅ Yes | Quick validation, mocked dependencies |
| `medium` | 30s - 60s | ⚠️ Limited | Moderate complexity, some I/O |
| `slow` | 60s - 120s | ❌ No | Complex operations, external dependencies |
| `very_slow` | > 120s | ❌ No | End-to-end workflows, comprehensive testing |

## 🔄 Execution Strategy

The runner automatically determines the optimal execution strategy:

### **Parallel Execution**
- Unit tests (all speeds)
- Fast core tests
- Independent, isolated tests
- Default: 3 workers, configurable

### **Sequential Execution**
- Medium/slow core tests
- All integration tests
- All API tests
- All real/E2E tests
- Resource-intensive tests

## 📈 Sample Output

```
🚀 COMPREHENSIVE TEST RUNNER
================================================================================
📋 Selected 8 tests for execution

📑 TEST EXECUTION PLAN:
   UNIT         - 3 tests
   CORE         - 5 tests

🔄 EXECUTION STRATEGY:
   Parallel: 5 tests (unit + fast core)
   Sequential: 3 tests (slow + integration + api)

🏃‍♂️ Running 5 tests in parallel (max 4 workers)...

🧪 Running: Agent Core Functionality
   File: tests/unit/test_agent_core.py
   Category: UNIT | Speed: FAST
   Info: Core agent functionality, tool management, sub-agents
   ==================================================
   ✅ PASSED (21.8s)

🐌 Running 3 tests sequentially...

📊 Sequential Progress: 1/3
🧪 Running: Model Validation
   File: tests/core/test_model_validation.py
   Category: CORE | Speed: MEDIUM
   Info: Pydantic model validation and error handling
   ==================================================
   ✅ PASSED (16.0s)

================================================================================
🎯 COMPREHENSIVE TEST EXECUTION SUMMARY
================================================================================
📊 OVERALL RESULTS:
   Total Tests: 8
   Passed: 8 ✅
   Failed: 0 ❌
   Success Rate: 100.0%
   Total Duration: 45.2s

📂 CATEGORY BREAKDOWN:
   UNIT         -  3✅  0❌ (100.0%)   15.4s
   CORE         -  5✅  0❌ (100.0%)   29.8s

⚡ SPEED BREAKDOWN:
   FAST         -  5 tests, avg   6.2s
   MEDIUM       -  3 tests, avg  14.9s

⏱️  PERFORMANCE SUMMARY:
   Slowest Tests:
      ✅ Vision Processing                     23.1s
      ✅ Knowledge Base Core                   18.7s
      ✅ Model Validation                      16.0s
      ✅ Agent Core Functionality              15.8s
      ✅ File Attachments                      12.3s
================================================================================
```

## 🆚 Comparison with Legacy Runners

| Feature | Legacy `run_tests.py` | New `run_comprehensive_tests.py` |
|---------|----------------------|-----------------------------------|
| **Progress Feedback** | Basic | Real-time with visual indicators |
| **Parallel Execution** | None | Smart parallel + sequential |
| **Test Categorization** | Manual | Automatic with metadata |
| **Performance Analytics** | None | Comprehensive timing analysis |
| **Filtering Options** | Limited | Extensive (category, speed, deps) |
| **Failure Reporting** | Basic | Detailed with context |
| **Configuration** | Hardcoded | Flexible command-line options |

## 🔧 Configuration

Tests are defined with rich metadata in the runner:

```python
TestFile(
    "tests/unit/test_agent_core.py",        # File path
    "Agent Core Functionality",             # Display name
    TestCategory.UNIT,                      # Category
    TestSpeed.FAST,                         # Speed classification
    timeout=60,                             # Timeout in seconds
    description="Core agent functionality..." # Description
)
```

## 🚦 Migration Guide

### **From `run_tests.py`**
```bash
# Old way
python3 tests/run_tests.py --mock

# New way
python3 tests/run_comprehensive_tests.py --categories unit core integration --no-server --no-api-key
```

### **From `run_core_tests_fast.py`**
```bash
# Old way
python3 tests/run_core_tests_fast.py

# New way
python3 tests/run_comprehensive_tests.py --categories core
```

## 🛠️ Development

### **Adding New Tests**
1. Add the test file to the `_define_test_suite()` method
2. Specify appropriate category, speed, and dependencies
3. Set realistic timeout based on test complexity
4. Add descriptive information for reporting

### **Modifying Categories**
Categories and speeds are defined as enums and can be extended:
- `TestCategory`: Add new test types
- `TestSpeed`: Add new speed classifications

### **Performance Optimization**
- Fast tests run in parallel (3-5 workers recommended)
- Slow tests run sequentially to avoid resource conflicts
- Timeouts prevent hanging tests
- Progress indicators provide feedback during long operations

## 📝 Best Practices

1. **Use Appropriate Categories**: Choose the most specific category for your test
2. **Set Realistic Timeouts**: Allow sufficient time but prevent indefinite hanging
3. **Mark Dependencies**: Clearly indicate server/API requirements
4. **Optimize for Speed**: Prefer mocked dependencies for faster feedback
5. **Provide Context**: Include meaningful descriptions for complex tests

## 🎯 Future Enhancements

- **Test Dependency Management**: Automatic dependency resolution
- **Dynamic Parallelization**: Adjust workers based on system resources
- **Historical Analytics**: Track performance trends over time
- **Integration with CI/CD**: Export results in standard formats
- **Test Selection by Tags**: More granular filtering options 