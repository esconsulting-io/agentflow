# Verbose Behavior Tests

This directory contains comprehensive tests for the verbose flag behavior in AgentFlow.

## Overview

The verbose flag controls the granularity of execution visibility returned to the frontend:

- **`verbose: True`**: Shows complete execution trace including START, DELTA, and END events from agents, tools, and sub-agents
- **`verbose: False`**: Shows only the final results, hiding START events from nested executions while preserving internal processing

## Test Files

### `test_verbose_behavior.py`
Unit tests that verify the core event filtering logic without requiring full agent execution.

**Key Tests:**
- `test_verbose_true_shows_all_events()`: Verifies that `verbose=True` shows START events from all sources
- `test_verbose_false_hides_nested_events()`: Verifies that `verbose=False` hides START events from tools/sub-agents
- `test_sub_agent_verbose_behavior()`: Tests verbose behavior specifically with sub-agent calls
- `test_internal_processing_still_works()`: Ensures conversation history is preserved regardless of verbose setting
- `test_event_filtering_logic()`: Tests the core filtering logic from `Executable.run()`

### `test_verbose_integration.py`
Integration tests that run real agents with tools and sub-agents to verify behavior in practice.

**Key Tests:**
- `test_real_agent_verbose_true()`: Real agent execution with `verbose=True`
- `test_real_agent_verbose_false()`: Real agent execution with `verbose=False`
- `test_real_sub_agent_verbose_behavior()`: Sub-agent execution with both verbose settings
- `test_streaming_vs_non_streaming_verbose()`: Tests how verbose interacts with streaming
- `test_conversation_history_preserved()`: Ensures conversation continuity

## Running the Tests

### Run Core Logic Tests Only
```bash
source .venv/bin/activate
python -m pytest tests/core/test_verbose_behavior.py -v
```

### Run Integration Tests
```bash
source .venv/bin/activate
python -m pytest tests/core/test_verbose_integration.py -v
```

### Run All Verbose Tests
```bash
source .venv/bin/activate
python -m pytest tests/core/test_verbose*.py -v
```

### Run a Specific Test
```bash
source .venv/bin/activate
python -m pytest tests/core/test_verbose_behavior.py::TestVerboseBehavior::test_event_filtering_logic -v
```

## Event Filtering Logic

The core logic implemented in `framework/models/executable.py`:

```python
# Control event emission based on stream and verbose parameters
if event.type == EventType.DELTA:
    if stream:
        yield event
elif event.type == EventType.START:
    if verbose:
        yield event
elif event.type == EventType.END:
    if stream or verbose or event.call_id == call_id:
        yield event
elif event.type == EventType.ERROR:
    yield event  # Always emitted
```

## Expected Behavior by Scenario

### 1. Answer Without Tool Calls

| Verbose | Events Returned |
|---------|----------------|
| `True`  | Agent START, Agent DELTA, Agent END |
| `False` | Agent DELTA, Agent END (no START) |

### 2. Answer With Tool Calls

| Verbose | Events Returned |
|---------|----------------|
| `True`  | Agent START, Tool START, Tool END, Agent DELTA, Agent END |
| `False` | Tool END, Agent DELTA, Agent END (no START events) |

### 3. Answer With Sub-Agent + Nested Tools

| Verbose | Events Returned |
|---------|----------------|
| `True`  | All START/END events from agent, sub-agent, and nested tools |
| `False` | Only END events from each level (no START events) |

## Key Implementation Notes

1. **START Events**: Only visible when `verbose=True`
2. **DELTA Events**: Only visible when `stream=True`
3. **END Events**: Visible when `stream=True` OR `verbose=True` OR it's the main call
4. **ERROR Events**: Always visible regardless of settings
5. **Internal Processing**: Tool and sub-agent results are always processed internally for conversation history, regardless of verbose setting

## Debugging

To run tests with detailed output:

```bash
python -c "
import asyncio
from tests.core.test_verbose_behavior import TestVerboseBehavior

async def debug_test():
    test = TestVerboseBehavior()
    test.setup_method()
    await test.test_verbose_true_shows_all_events()
    await test.test_verbose_false_hides_nested_events()
    print('Debug tests completed!')

asyncio.run(debug_test())
"
```

This will show detailed console output explaining what each test is verifying and the results.