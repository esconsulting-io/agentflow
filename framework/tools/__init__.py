"""
framework.tools package.

Keep imports lazy to avoid circular import chains during framework initialization.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from framework.tools.tool import Tool
    from framework.tools.tool_manager import ToolManager


def __getattr__(name: str) -> Any:  # pragma: no cover
    if name == "Tool":
        from framework.tools.tool import Tool as _Tool

        return _Tool
    if name == "ToolManager":
        from framework.tools.tool_manager import ToolManager as _ToolManager

        return _ToolManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["Tool", "ToolManager"]
