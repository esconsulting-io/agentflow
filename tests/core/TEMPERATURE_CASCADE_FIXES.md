# Temperature Cascade Fixes

## Overview

This document details the fixes applied to ensure that `temperature_override` properly cascades from frontend requests through to sub-agents and tool calls, similar to how we fixed the `verbose` flag.

## Issues Found and Fixed

### 🐛 Issue 1: Sub-agent Tool Calls Missing Temperature
**File**: `agentflow/framework/agents/agent.py`  
**Problem**: When a master agent calls a sub-agent as a tool, the `temperature_override` was not passed through.

**Fix**:
```python
# Before (line 1272):
async for event in sub_agent.run(
    input=tool_call["function"]["arguments"],
    call_id=tool_call_id,
    parent_call_id=context.call_id,
    root_call_id=context.root_call_id,
    stream=context.stream,
    verbose=context.verbose,
    conversation_id=context.conversation_id,
    message_id=context.message_id,
    conversation_history=context.conversation_history
):

# After:
async for event in sub_agent.run(
    input=tool_call["function"]["arguments"],
    call_id=tool_call_id,
    parent_call_id=context.call_id,
    root_call_id=context.root_call_id,
    stream=context.stream,
    verbose=context.verbose,
    conversation_id=context.conversation_id,
    message_id=context.message_id,
    conversation_history=context.conversation_history,
    # Pass LLM overrides from parent agent
    model_override=model_override,
    temperature_override=temperature_override
):
```

### 🐛 Issue 2: Tool Calls Missing Temperature for Sub-agent Tools
**File**: `agentflow/framework/agents/agent.py`  
**Problem**: Regular tool execution wasn't passing LLM overrides, which meant sub-agents registered as tools wouldn't receive temperature.

**Fix**:
```python
# Before (line 1198):
async for event in tool.run(
    input=tool_call["function"]["arguments"],
    call_id=tool_call_id,
    parent_call_id=context.call_id,
    root_call_id=context.root_call_id,
    stream=context.stream,
    conversation_id=context.conversation_id,
    message_id=context.message_id,
    verbose=context.verbose
):

# After:
async for event in tool.run(
    input=tool_call["function"]["arguments"],
    call_id=tool_call_id,
    parent_call_id=context.call_id,
    root_call_id=context.root_call_id,
    stream=context.stream,
    conversation_id=context.conversation_id,
    message_id=context.message_id,
    verbose=context.verbose,
    # Pass LLM overrides for sub-agent tools
    model_override=model_override,
    temperature_override=temperature_override
):
```

### 🔧 Issue 3: Method Signature Updates
**File**: `agentflow/framework/agents/agent.py`  
**Problem**: The `_execute_tool_calls` method didn't accept temperature parameters, so they couldn't be passed through.

**Fix**:
```python
# Before:
async def _execute_tool_calls(self, 
                             tool_calls: List[Dict[str, Any]], 
                             context: ExecutionContext,
                             content: str = "") -> AsyncIterator[Event]:

# After:
async def _execute_tool_calls(self, 
                             tool_calls: List[Dict[str, Any]], 
                             context: ExecutionContext,
                             content: str = "",
                             model_override: Optional[str] = None,
                             temperature_override: Optional[float] = None) -> AsyncIterator[Event]:
```

And the corresponding call site:
```python
# Before:
async for tool_event in self._execute_tool_calls(tool_calls, context, content_buffer):

# After:
async for tool_event in self._execute_tool_calls(tool_calls, context, content_buffer, model_override, temperature_override):
```

## What Was Already Working Correctly ✅

1. **Frontend Request Handling**: `BaseAgentRequest.temperature_override` field exists
2. **API Endpoint Processing**: `build_llm_overrides()` correctly extracts temperature from request
3. **Main Agent Execution**: `agent.run()` accepts `temperature_override` parameter
4. **Sub-agent execute_as_tool**: Already accepts `temperature` parameter and passes it as `temperature_override`
5. **Agent Chat Method**: Correctly applies temperature override to LLM config
6. **Direct Sub-agent Endpoint**: Uses `build_execution_kwargs` which includes LLM overrides

## Temperature Cascade Flow

### Complete Flow (After Fixes)
```
Frontend Request (temperature_override: 0.3)
    ↓
API Endpoint (build_llm_overrides)
    ↓
Agent.run(temperature_override=0.3)
    ↓
Agent._do(temperature_override=0.3)
    ↓
Agent.chat(temperature_override=0.3) → LLM Config
    ↓
Agent._execute_tool_calls(temperature_override=0.3)
    ↓
[Tool Call to Sub-agent]
    ↓
SubAgent.run(temperature_override=0.3)
    ↓
SubAgent.chat(temperature_override=0.3) → LLM Config
    ↓
[Nested Tool Calls] (inherit temperature)
```

### Key Components

1. **BaseAgentRequest**: Contains `temperature_override: Optional[float] = None`
2. **build_llm_overrides()**: Extracts temperature from request into kwargs
3. **Agent._do()**: Receives temperature_override parameter
4. **Agent._execute_tool_calls()**: Now receives and passes temperature_override
5. **SubAgent.execute_as_tool()**: Receives temperature and passes as temperature_override
6. **Agent.chat()**: Applies temperature_override to LLM config

## Testing

### Verification Tests
- `test_temperature_cascade.py`: Comprehensive tests for temperature parameter flow
- Method signature verification: Ensures all methods accept required parameters
- Request model testing: Verifies BaseAgentRequest handles temperature correctly
- Cascade chain validation: Confirms theoretical soundness of parameter flow

### Manual Testing
```bash
# Test temperature cascade
cd agentflow
source .venv/bin/activate
python -c "from tests.core.test_temperature_cascade import TestTemperatureCascade; ..."
```

### API Testing with curl
```bash
# Test with temperature_override
curl -X POST "http://localhost:8000/agents/{agent_id}/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Use a sub-agent to help with this task",
    "conversation_id": "test-conv",
    "message_id": "test-msg",
    "temperature_override": 0.3
  }'
```

## Expected Behavior After Fixes

### Frontend Request with `temperature_override: 0.3`
- ✅ **Master Agent**: Uses temperature 0.3 for LLM calls
- ✅ **Sub-agents**: Inherit temperature 0.3 from parent
- ✅ **Nested Tools in Sub-agents**: Inherit temperature 0.3
- ✅ **Complete Cascade**: Temperature flows through entire execution tree

### Frontend Request with no temperature override
- ✅ **All Agents**: Use their default temperature settings
- ✅ **Consistent Behavior**: No unexpected temperature changes

## Root Cause Analysis

The temperature cascade issue occurred because:

1. **Missing Parameter Propagation**: Some execution paths weren't passing temperature_override through
2. **Incomplete Method Signatures**: `_execute_tool_calls` didn't accept temperature parameters
3. **Tool Execution Gap**: Regular tool calls weren't passing LLM overrides to sub-agent tools

This was similar to the verbose flag issue but affected LLM configuration instead of event visibility.

## Verification Checklist

- [x] ✅ BaseAgentRequest has temperature_override field
- [x] ✅ build_llm_overrides extracts temperature from requests
- [x] ✅ Agent._do accepts temperature_override parameter
- [x] ✅ Agent._execute_tool_calls accepts and passes temperature_override
- [x] ✅ Sub-agent tool calls receive temperature_override
- [x] ✅ Regular tool calls pass temperature_override for sub-agent tools
- [x] ✅ SubAgent.execute_as_tool receives and passes temperature
- [x] ✅ Agent.chat applies temperature_override to LLM config
- [x] ✅ Direct sub-agent execution uses temperature from request
- [x] ✅ Nested tool calls inherit temperature from parent sub-agent

Temperature now properly cascades from frontend requests through the entire execution hierarchy, ensuring consistent LLM behavior across all agents and sub-agents.