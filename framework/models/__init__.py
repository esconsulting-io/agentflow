"""
Framework Models Package
"""

__all__ = [
    "BaseAgentInfo",
    "HistoryMessage",
    "ToolRequest",
    "ToolResponse",
    "LLMParams",
    "RetryConfig",
    "AgentConfig",
    "AgentInfo",
    "MessageRole",
    "ExecutionType",
    "VisualTreatment",
    "IconVariant",
    "IconColor",
    "AnimationType",
    "RetryStrategy",
    "FileType",
    "VisionDetailLevel",
    "Executable",
    "Event",
    "EventType",
    "ExecutionContext",
]


def __getattr__(name: str):
    if name in {
        "BaseAgentInfo",
        "HistoryMessage",
        "LLMParams",
        "RetryConfig",
        "ToolRequest",
        "ToolResponse",
    }:
        from framework.models import core_models

        return getattr(core_models, name)

    if name in {
        "AnimationType",
        "ExecutionType",
        "FileType",
        "IconColor",
        "IconVariant",
        "MessageRole",
        "RetryStrategy",
        "VisionDetailLevel",
        "VisualTreatment",
    }:
        from framework.models import enums

        return getattr(enums, name)

    if name in {"Event", "EventType", "Executable", "ExecutionContext"}:
        from framework.models import executable

        return getattr(executable, name)

    if name in {"AgentConfig", "AgentInfo"}:
        from framework.models import agent_models

        return getattr(agent_models, name)

    raise AttributeError(f"module 'framework.models' has no attribute {name!r}")
