"""
Framework Models Package
"""

__all__ = [
    "BaseAgentInfo",
    "ToolRequest",
    "ToolResponse",
    "LLMParams",
    "AgentConfig",
    "MessageRole",
    "ExecutionType",
    "VisualTreatment",
    "IconVariant",
    "IconColor",
    "AnimationType",
    "RetryStrategy",
    "FileType",
    "Executable",
    "Event",
    "EventType",
    "ExecutionContext",
]


def __getattr__(name: str):
    if name in {
        "BaseAgentInfo",
        "LLMParams",
        "ToolRequest",
        "ToolResponse",
    }:
        from framework.models import core_models  # noqa: PLC0415  # LAYER-1: cycle via framework.models.core_models

        return getattr(core_models, name)

    if name in {
        "AnimationType",
        "ExecutionType",
        "FileType",
        "IconColor",
        "IconVariant",
        "MessageRole",
        "RetryStrategy",
        "VisualTreatment",
    }:
        from framework.models import enums  # noqa: PLC0415  # LAYER-1: cycle via framework.models.enums

        return getattr(enums, name)

    if name in {"Event", "EventType", "Executable", "ExecutionContext"}:
        from framework.models import executable  # noqa: PLC0415  # LAYER-1: cycle via framework.models.executable

        return getattr(executable, name)

    if name == "AgentConfig":
        from framework.models import agent_models  # noqa: PLC0415  # LAYER-1: cycle via framework.models.agent_models

        return getattr(agent_models, name)

    raise AttributeError(f"module 'framework.models' has no attribute {name!r}")
