"""
Tool exceptions module.

Re-exports tool-related exceptions from the main error handling module
for backward compatibility and cleaner imports.
"""

from config.error_handling import (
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
