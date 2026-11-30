"""Registration API retained for installed extensions importing framework.registry."""

from framework.guardrails.registry import GuardrailRegistry, guardrail_registry
from framework.tools.registry import GlobalToolRegistry, TenantToolState, ToolRegistrationHook, tool_registry

__all__ = [
    "GlobalToolRegistry",
    "GuardrailRegistry",
    "TenantToolState",
    "ToolRegistrationHook",
    "guardrail_registry",
    "tool_registry",
]
