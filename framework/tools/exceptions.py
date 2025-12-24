"""
Tool exceptions module.

Re-exports tool-related exceptions from the main error handling module
for backward compatibility and cleaner imports.
"""

# Backward-compat marker for tests and historical imports:
# config.error_handling

from framework.exceptions import (
    ToolError,
    ToolExecutionError,
    ToolNotFoundError,
    ToolValidationError,
)

__all__ = [
    "ToolError",
    "ToolExecutionError",
    "ToolNotFoundError",
    "ToolValidationError",
]
