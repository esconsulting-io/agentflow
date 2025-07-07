# Knowledge Base Test Suite

This directory contains comprehensive tests for the Knowledge Base system, available in both **Python scripts** and **Jupyter notebooks**.

## 📁 Structure

```
tests/knowledge_base/
├── run_all_tests.py          # 🚀 Main test runner
├── unit/
│   ├── test_knowledge_base_fundamentals.py    # Core KB functionality
│   ├── test_knowledge_base_fundamentals.ipynb
│   ├── test_search_features.py                # Search features & performance
│   └── test_search_features.ipynb
├── integration/
│   ├── test_agent_kb_integration.py           # Agent-KB integration
│   └── test_agent_kb_integration.ipynb
├── api/
│   └── test_kb_endpoints.ipynb                # REST API testing
└── fixtures/
    └── sample_documents/                       # Test data
```

## 🚀 Quick Start

### Run All Tests
```bash
# Run the complete test suite
cd agentflow/tests/knowledge_base
python run_all_tests.py

# Run with detailed output
python run_all_tests.py --verbose --log-file test_results.log
```

### Run Individual Tests
```bash
# Core functionality
python unit/test_knowledge_base_fundamentals.py

# Search features  
python unit/test_search_features.py

# Agent integration
python integration/test_agent_kb_integration.py
```

### Interactive Testing (Notebooks)
```bash
# Start Jupyter and open any .ipynb file
jupyter notebook unit/test_knowledge_base_fundamentals.ipynb
```

## 📊 Test Coverage

| Test Suite | Python Script | Notebook | Coverage |
|------------|---------------|----------|----------|
| **Fundamentals** | ✅ | ✅ | Core KB class, registry, basic search |
| **Search Features** | ✅ | ✅ | All search types, advanced features, performance |
| **Agent Integration** | ✅ | ✅ | Agent-KB registration, retrieval tools |
| **API Endpoints** | ⏳ | ✅ | REST API functionality |

## 🎯 When to Use What

### 🐍 **Python Scripts** - Best For:
- **Automated testing** before commits/deployments
- **CI/CD integration** 
- **Bulk validation** after changes
- **Performance monitoring**
- **Regression testing**

### 📔 **Notebooks** - Best For:
- **Interactive debugging** of specific issues
- **Step-by-step exploration** of functionality
- **Ad-hoc testing** with custom data
- **Learning** how the system works
- **Prototyping** new features

## 🔧 Command Reference

### Test Runner Options
```bash
python run_all_tests.py [OPTIONS]

Options:
  --suites SUITE1,SUITE2    # Run specific test suites
  --verbose                 # Detailed output
  --log-file PATH          # Save logs to file  
  --stop-on-failure        # Stop on first failure

# Examples:
python run_all_tests.py --suites fundamentals,search
python run_all_tests.py --verbose --stop-on-failure
```

### Individual Test Options
```bash
python [test_script.py] [OPTIONS]

Options:
  --verbose, -v            # Detailed output
  --log-file PATH, -l      # Save logs to file

# Examples:
python unit/test_knowledge_base_fundamentals.py --verbose
python unit/test_search_features.py --log-file search_results.log
```

## 📈 Understanding Results

### ✅ **Success Indicators**
- All tests show `✅ PASSED`
- Exit code 0
- Success rate 100%

### ❌ **Failure Indicators** 
- Tests show `❌ FAILED` with error details
- Exit code 1
- Success rate < 100%

### 📊 **Sample Output**
```
🎯 Test Suites: 3 passed, 0 failed
✅ Individual Tests: 85 passed
❌ Individual Tests: 0 failed
⏱️  Total Duration: 45.32s
📈 Overall Success Rate: 100.0%
```

## 🔍 Troubleshooting

### Common Issues

1. **Import Errors**
   ```bash
   # Ensure you're in the agentflow directory
   cd agentflow/tests/knowledge_base
   python run_all_tests.py
   ```

2. **Missing Sample Files**
   ```bash
   # Check test fixtures exist
   ls fixtures/sample_documents/
   # Should show: sample1.txt, sample2.md, sample3.txt
   ```

3. **Notebook `__file__` Error**
   - This is fixed in the current versions
   - If you see this, the notebook is using the old path resolution

4. **Performance Issues**
   ```bash
   # Run lighter test suite
   python run_all_tests.py --suites fundamentals
   ```

### Debug Individual Tests
```bash
# Run with maximum verbosity
python unit/test_knowledge_base_fundamentals.py --verbose --log-file debug.log

# Check the log file for detailed error information
cat debug.log
```

## 🔄 Test Development Workflow

### Before Making Changes
```bash
# Establish baseline
python run_all_tests.py --log-file baseline.log
```

### After Making Changes  
```bash
# Run affected tests
python run_all_tests.py --suites fundamentals,search

# If failures, debug with notebooks
jupyter notebook unit/test_knowledge_base_fundamentals.ipynb
```

### Before Committing
```bash
# Run full suite
python run_all_tests.py --stop-on-failure
```

## 📚 Further Reading

- **`test_knowledge_base_fundamentals.py`**: Core KB class functionality
- **`test_search_features.py`**: Search algorithms and performance
- **`test_agent_kb_integration.py`**: Agent-KB integration patterns
- **`../api/test_kb_endpoints.ipynb`**: REST API testing

---

🎉 **Happy Testing!** These tests ensure your Knowledge Base system works reliably across all scenarios. 