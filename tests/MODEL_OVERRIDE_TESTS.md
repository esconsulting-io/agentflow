# Model Override Tests

This document describes the tests added to prevent regression of the model override bug that was fixed.

## Background

**Bug Fixed:** Model and temperature overrides from the frontend were not being applied correctly due to a parameter name mismatch in the `build_llm_overrides()` function.

**Issue:** The function was stripping the `_override` suffix from parameter names, causing the agent's `_do()` method to not receive the override values.

**Fix:** Modified `build_llm_overrides()` to preserve the full parameter names (`model_override`, `temperature_override`).

## Tests Added

### 1. Unit Tests (`tests/unit/test_kwargs_utils.py`)

**Purpose:** Test the `build_llm_overrides()` and `build_execution_kwargs()` functions directly.

**Key Test Cases:**
- `test_no_overrides()` - Ensures empty dict when no overrides provided
- `test_model_override_only()` - Tests model override in isolation  
- `test_temperature_override_only()` - Tests temperature override in isolation
- `test_both_overrides()` - Tests both overrides together
- `test_temperature_zero_override()` - Tests edge case of temperature=0.0
- `test_parameter_names_preserved()` - **Critical test** - ensures `_override` suffix is preserved
- `test_missing_attributes()` - Tests robustness with incomplete request objects

**Running Unit Tests:**
```bash
PYTHONPATH=. python3 tests/unit/test_kwargs_utils.py
```

### 2. API Integration Tests (`tests/api/test_api_comprehensive.py`)

**Purpose:** Test the complete end-to-end model override functionality via HTTP API.

**Tests Added to `test_execution_endpoints()`:**
- **Test 4:** Model override with `gpt-4o-mini` and `temperature_override: 0.9`
- **Test 5:** Temperature override edge case with `temperature_override: 0.0`
- **Test 6:** Both model and temperature overrides together

**Key Validation:**
- Verifies `models_used` field in response shows the overridden model
- Ensures requests complete successfully with overrides
- Tests edge cases like temperature=0.0

**Running API Tests:**
The API tests are part of the comprehensive test suite and require a running server.

## Test Coverage

**What the tests protect against:**
1. ❌ Parameter name stripping (the original bug)
2. ❌ Temperature=0.0 being treated as None/falsy
3. ❌ Model overrides being ignored
4. ❌ Integration failures between frontend → backend → LLM service

**Validation methods:**
- **Unit level:** Direct function testing with assertions
- **API level:** HTTP request/response validation with model usage tracking
- **Integration level:** End-to-end flow through the complete system

## Usage in CI/CD

These tests should be run:
- ✅ On every commit touching `kwargs_utils.py`
- ✅ On every commit touching `execution.py` endpoints
- ✅ Before any release
- ✅ As part of regression testing

## Quick Manual Verification

```bash
# 1. Run unit tests
PYTHONPATH=. python3 tests/unit/test_kwargs_utils.py

# 2. Test API manually
export AGENT_ID="<your-agent-id>"
curl -X POST "http://localhost:8000/agent/$AGENT_ID/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Say hello",
    "model_override": "gpt-4o-mini",
    "temperature_override": 0.9,
    "stream": false
  }'
```

**Expected:** Response should show `"models_used": ["gpt-4o-mini"]` and cost should be significantly lower than gpt-4o. 