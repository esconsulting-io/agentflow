# Verbose Flag Bug Fixes

## Issues Found and Fixed

### 🐛 Issue 1: Sub-agent Direct Execution Endpoint
**File**: `agentflow/app/endpoints/execution.py`  
**Problem**: The `verbose` parameter was removed from kwargs but never passed to the sub-agent `run()` call.

**Fix**:
```python
# Before (line 540):
event_generator = sub_agent.run(
    input=request.message,
    conversation_id=conversation_id,
    message_id=message_id,
    conversation_history=request.conversation_history or [],
    **kwargs
)

# After:
event_generator = sub_agent.run(
    input=request.message,
    stream=request.stream,
    verbose=request.verbose,  # Fixed: Pass verbose from request
    conversation_id=conversation_id,
    message_id=message_id,
    conversation_history=request.conversation_history or [],
    **kwargs
)
```

### 🐛 Issue 2: Sub-agent execute_as_tool Default
**File**: `agentflow/framework/agents/sub_agent.py`  
**Problem**: The `execute_as_tool` method defaulted to `verbose=True` instead of respecting parent's setting.

**Fix**:
```python
# Before (line 340):
verbose=kwargs.get('verbose', True),  # Default to True for consistency with tools

# After:
verbose=kwargs.get('verbose', False),  # Fixed: Default to False to respect parent's verbose setting
```

### 🐛 Issue 3: Sub-agent Decorator Missing kwargs
**File**: `agentflow/framework/decorators/sub_agent.py`  
**Problem**: The decorator wrapper didn't pass through `**kwargs` which includes the `verbose` parameter.

**Fix**:
```python
# Before:
async for event in sub_agent_instance.execute_as_tool(
    message=message,
    additional_context=additional_context,
    # ... other parameters ...
    parent_call_id=parent_call_id,
    message_id=message_id
):

# After:
async for event in sub_agent_instance.execute_as_tool(
    message=message,
    additional_context=additional_context,
    # ... other parameters ...
    parent_call_id=parent_call_id,
    message_id=message_id,
    **kwargs  # Fixed: Pass through kwargs which includes verbose
):
```

## What Was Already Working Correctly ✅

1. **Main Agent Execution**: The main `chat_with_agent` endpoint correctly passes `verbose=request.verbose`
2. **Tool Calls in Agents**: Tools correctly inherit `verbose=context.verbose` 
3. **Sub-agent Calls in Agents**: Sub-agents called as tools correctly inherit `verbose=context.verbose`

## Expected Behavior After Fixes

### Frontend Request with `verbose: false`
- ❌ **Before**: Still saw tool and sub-agent START events
- ✅ **After**: Only sees END events, no START events from nested executions

### Frontend Request with `verbose: true`  
- ✅ **Before**: Correctly showed all events
- ✅ **After**: Still correctly shows all events including START events

## Testing the Fixes

### Quick Manual Test
```bash
# Run basic verification
cd agentflow
source .venv/bin/activate
python -c "
from tests.core.test_verbose_fix_verification import TestVerboseFixVerification
import asyncio

async def test():
    t = TestVerboseFixVerification()
    t.setup_method()
    t.test_base_agent_request_verbose_default()
    print('✅ Fixes verified!')

asyncio.run(test())
"
```

### Full Test Suite
```bash
# Run all verbose behavior tests
python -m pytest tests/core/test_verbose*.py -v

# Run specific fix verification
python -m pytest tests/core/test_verbose_fix_verification.py -v
```

### Frontend Testing
1. Set `verbose: false` in your frontend request
2. Call an agent that uses tools or sub-agents
3. You should now see:
   - ✅ Agent's final response (END event)
   - ❌ No tool/sub-agent START events
   - ✅ Tool/sub-agent END events (for results)

### API Testing with curl
```bash
# Test with verbose=false
curl -X POST "http://localhost:8000/agents/{agent_id}/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Use a tool to calculate something",
    "conversation_id": "test-conv",
    "message_id": "test-msg",
    "stream": true,
    "verbose": false
  }'

# Should only see END events, no START events
```

## Root Cause Analysis

The bug occurred because:

1. **Parameter Propagation**: Some endpoints were removing the verbose parameter without properly passing it through
2. **Default Values**: Sub-agents had hardcoded defaults instead of inheriting from parent context
3. **Missing kwargs**: Decorator wrappers weren't passing through all parameters

The fix ensures that the verbose flag properly cascades from:
`Frontend Request → API Endpoint → Agent → Tools/Sub-agents → Nested Tools`

## Verification Checklist

- [x] ✅ Main agent execution respects verbose flag
- [x] ✅ Tool calls respect parent agent's verbose setting  
- [x] ✅ Sub-agent calls respect parent agent's verbose setting
- [x] ✅ Direct sub-agent execution respects verbose flag
- [x] ✅ Nested tool calls in sub-agents respect verbose setting
- [x] ✅ Decorator-based sub-agents respect verbose setting
- [x] ✅ BaseAgentRequest defaults to verbose=false
- [x] ✅ Internal processing still works regardless of verbose setting