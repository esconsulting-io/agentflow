# Test Environment Setup Guide

This guide ensures you have the proper environment configuration for running AgentFlow tests, particularly real API integration tests.

## 🚨 Critical: Environment Variables Required

AgentFlow tests require real API keys to validate production functionality. **Missing API keys will cause test failures.**

### Required Environment Variables

Create a `.env` file in the `agentflow/` directory with the following:

```bash
# Environment
ENVIRONMENT=development

# API Keys (REQUIRED for real tests)
OPENAI_API_KEY=sk-proj-YOUR_OPENAI_API_KEY_HERE
PERPLEXITY_API_KEY=pplx-YOUR_PERPLEXITY_API_KEY_HERE

# Server Configuration
SERVER_HOST=0.0.0.0
SERVER_PORT=8000

# Logging
LOG_LEVEL=INFO
```

### Obtaining API Keys

#### OpenAI API Key
1. Visit [OpenAI Platform](https://platform.openai.com/api-keys)
2. Create a new API key
3. Copy the key (starts with `sk-proj-` or `sk-`)
4. Add to your `.env` file: `OPENAI_API_KEY=sk-proj-...`

#### Perplexity API Key (Optional)
1. Visit [Perplexity Pro Dashboard](https://www.perplexity.ai/settings/api)
2. Generate an API key
3. Copy the key (starts with `pplx-`)
4. Add to your `.env` file: `PERPLEXITY_API_KEY=pplx-...`

## 🛠️ Test Categories and Requirements

### Real API Tests (Require API Keys)
These tests **MUST** have valid API keys and **WILL FAIL** without them:

- `test_real_end_to_end.py` - Requires OpenAI API key + running server
- `test_real_llm_integration.py` - Requires OpenAI API key
- `test_integration_openai.py` - Requires OpenAI API key
- `test_production_readiness.py` - Uses real APIs when available

### Mock/Framework Tests (No API Keys Required)
These tests work without API keys:

- `test_integration_mock.py` - Uses mock services
- `test_core/` - Framework functionality tests
- `test_api/` - Some API endpoint tests (server required)

## 🚀 Server Setup for API Tests

Some tests require the backend server to be running:

```bash
cd agentflow
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

## 🧪 Running Tests

### Run All Tests
```bash
cd agentflow
python3 tests/run_tests.py --all
```

### Run Specific Test Categories
```bash
# Real API tests (requires API keys)
python3 tests/run_tests.py --real-end-to-end --openai

# Mock tests (no API keys needed)
python3 tests/run_tests.py --mock --core

# API endpoint tests (requires server)
python3 tests/run_tests.py --api --cancellation-api
```

## 🔍 Environment Validation

Tests now include automatic environment validation that will catch missing API keys **immediately**:

```python
from tests.utils.env_validator import validate_real_api_environment

# This will fail fast if API keys are missing
validate_real_api_environment()
```

## ⚠️ Common Issues and Solutions

### Issue: `OPENAI_API_KEY environment variable is required`
**Solution:** 
1. Check your `.env` file exists in `agentflow/` directory
2. Verify the API key is correctly formatted (starts with `sk-`)
3. Ensure no extra spaces or quotes around the key

### Issue: `Backend server is not running on localhost:8000`
**Solution:**
```bash
cd agentflow
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### Issue: `Event validation failed` in real tests
**Solution:**
1. Verify your OpenAI API key has sufficient credits/quota
2. Check network connectivity to OpenAI API
3. Ensure you're not using an expired or revoked API key

### Issue: Tests pass but with "mock services detected" warnings
**Solution:**
1. This means tests fell back to mocks instead of real APIs
2. Check your API key configuration
3. Verify the `.env` file is being loaded correctly

## 🎯 Best Practices

1. **Always use `.env` file** - Never hardcode API keys in test files
2. **Run environment validation first** - Use the built-in validator before running tests
3. **Check server status** - Ensure server is running before API tests
4. **Monitor API quota** - Real tests consume OpenAI API credits
5. **Use test categories** - Run appropriate tests for your environment

## 🔐 Security Notes

- **Never commit `.env` files** to version control
- **Use separate API keys** for testing vs production
- **Rotate API keys** periodically
- **Monitor API usage** to detect unauthorized access

## 📋 Environment Checklist

Before running tests, verify:

- [ ] `.env` file exists in `agentflow/` directory
- [ ] `OPENAI_API_KEY` is set and valid (starts with `sk-`)
- [ ] `PERPLEXITY_API_KEY` is set (if needed)
- [ ] Backend server is running (for API tests)
- [ ] Network connectivity to OpenAI API
- [ ] Sufficient API credits/quota available

## 🚨 Critical Testing Philosophy

**The purpose of testing is to catch real errors, not to make tests pass.**

Real API tests **SHOULD FAIL** when:
- API keys are missing or invalid
- Network connectivity issues exist
- API rate limits are exceeded
- Real bugs exist in the framework

**Do not mock or skip tests to make them pass** - fix the underlying issues instead.

This ensures our testing validates the **actual production system** that clients will use.

## 🚀 **NEW: Advanced Test Runner**

We now provide a comprehensive, parallelized test runner with enhanced capabilities:

### **Quick Start**
```bash
# Fast development feedback (recommended for daily use)
python3 tests/run_comprehensive_tests.py --categories unit core --speeds fast --no-server

# Pre-commit validation
python3 tests/run_comprehensive_tests.py --speeds fast medium --no-api-key

# Full production validation
python3 tests/run_comprehensive_tests.py
```

### **Key Features**
- **3.6x Faster**: Intelligent parallel execution for independent tests
- **Real-time Progress**: Visual indicators and timing for each test
- **Smart Filtering**: By category (unit, core, integration, api, real), speed, and dependencies
- **Comprehensive Analytics**: Performance metrics, failure analysis, and timing breakdown
- **Developer Friendly**: Clear output, progress tracking, and detailed failure reports

### **Test Categories**
- **Unit Tests**: Fast, isolated component testing (no external dependencies)
- **Core Tests**: Framework functionality validation (minimal dependencies)
- **Integration Tests**: Component interaction validation (mock services)
- **API Tests**: HTTP endpoint validation (requires running server)
- **Real Tests**: External service integration (requires API keys)

📖 **[Complete Documentation](../tests/COMPREHENSIVE_TEST_RUNNER.md)**

### **Migration from Legacy Runners**
```bash
# Old way
python3 tests/run_tests.py --mock

# New way (faster and more informative)
python3 tests/run_comprehensive_tests.py --categories unit core integration --no-server --no-api-key
```

The legacy test runners still work, but the new comprehensive runner provides significantly better performance and developer experience. 