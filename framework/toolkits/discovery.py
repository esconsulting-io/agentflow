"""ToolKit package discovery.

ToolKit modules are imported for their side effects: ``@tool`` decorators run
at import time and register tools in the same global registry as first-party
tools. This keeps the prototype small and preserves AgentFlow's existing tool
validation, disclosure, and execution path.
"""

from framework.tools.discovery import ToolDiscoveryResult, import_tool_modules


def import_toolkit_modules(package: str = "toolkits", *, raise_on_failure: bool = True) -> ToolDiscoveryResult:
    """Recursively import ToolKit modules from ``package``."""
    return import_tool_modules(package, raise_on_failure=raise_on_failure)
