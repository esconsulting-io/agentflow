# Archive Directory

This directory contains legacy and debugging test files that have been superseded by the optimized test suite.

## Archived Files

### `agent_walkthrough_real.py` (89KB, 2291 lines)
**Reason for archiving**: Too slow for regular development use (5+ minutes execution time)
**Replaced by**: `test_integration_openai.py` (fast version with same coverage)
**Status**: Functional but not recommended for regular use

### `debug_tool_calling.py`
**Reason for archiving**: Debugging script used during development
**Purpose**: Was used to diagnose and fix tool calling issues
**Status**: No longer needed - issues have been resolved

## Usage

These files are kept for reference but are not part of the active test suite. If you need to run the slow comprehensive tests for some reason:

```bash
# Run archived slow test (not recommended)
python3 tests/archive/agent_walkthrough_real.py
```

## Migration Notes

- All functionality from archived tests has been preserved in the optimized test suite
- The fast versions provide the same validation coverage with better performance
- No functionality has been lost in the consolidation process 