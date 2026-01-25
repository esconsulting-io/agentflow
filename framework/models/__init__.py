"""
Framework Models Package
"""

__all__ = [
    # Core Models
    "BaseAgentInfo",
    "ToolInfoResponse",
    "HistoryMessage",
    "ToolRequest",
    "ToolResponse",
    "LLMParams",
    "RetryConfig",
    # Agent Models
    "QueryRewriterConfig",
    "RerankerConfig",
    "PlanningConfig",
    "ReflectionConfig",
    "RetrievalConfig",
    "KnowledgeConfig",
    "AgentConfig",
    "AgentInfo",
    "AgentInfoResponse",
    "SubAgentInfo",
    "SubAgentInfoResponse",
    # Enums
    "MessageRole",
    "ExecutionType",
    "VisualTreatment",
    "IconVariant",
    "IconColor",
    "AnimationType",
    "RetryStrategy",
    "FileType",
    "VisionDetailLevel",
    # Executable Protocol & Event System
    "Executable",
    "Event",
    "EventType",
    "ExecutionContext",
]


def __getattr__(name: str):
    # Core models
    if name in {
        "BaseAgentInfo",
        "HistoryMessage",
        "LLMParams",
        "RetryConfig",
        "ToolInfoResponse",
        "ToolRequest",
        "ToolResponse",
    }:
        from framework.models import core_models

        return getattr(core_models, name)

    # Enums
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

    # Executable/event system
    if name in {"Event", "EventType", "Executable", "ExecutionContext"}:
        from framework.models import executable

        return getattr(executable, name)

    # Agent models (heavier)
    if name in {
        "AgentConfig",
        "AgentInfo",
        "AgentInfoResponse",
        "KnowledgeConfig",
        "PlanningConfig",
        "QueryRewriterConfig",
        "ReflectionConfig",
        "RerankerConfig",
        "RetrievalConfig",
        "SubAgentInfo",
        "SubAgentInfoResponse",
    }:
        from framework.models import agent_models

        return getattr(agent_models, name)

    raise AttributeError(f"module 'framework.models' has no attribute {name!r}")
