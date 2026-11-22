"""
Knowledge package.
"""

__all__ = [
    "KnowledgeBase",
    "SearchType",
    "Document",
    "BaseKnowledgeSource",
    "BaseEmbedder",
    "BaseQueryProcessor",
    "QueryProcessorResult",
    "QueryProcessorConfig",
    "MultiQueryProcessor",
    "QueryPipeline",
    "ContextualChunkProcessor",
    "ContextualConfig",
    "LiteLLMEmbedder",
    "ReciprocalRankFusion",
]


def __getattr__(name: str):
    if name in {
        "BaseEmbedder",
        "BaseKnowledgeSource",
        "Document",
    }:
        from framework.knowledge import base

        return getattr(base, name)

    if name == "LiteLLMEmbedder":
        from framework.knowledge import embedders

        return getattr(embedders, name)

    if name == "KnowledgeBase":
        from framework.knowledge.knowledge_base import KnowledgeBase

        return KnowledgeBase

    if name == "ReciprocalRankFusion":
        from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion

        return ReciprocalRankFusion

    if name in {"ContextualConfig", "ContextualChunkProcessor"}:
        from framework.knowledge import processors

        return getattr(processors, name)

    if name in {
        "BaseQueryProcessor",
        "MultiQueryProcessor",
        "QueryPipeline",
        "QueryProcessorConfig",
        "QueryProcessorResult",
    }:
        from framework.knowledge import query_processors

        return getattr(query_processors, name)

    if name == "SearchType":
        from framework.knowledge.search_models import SearchType

        return SearchType

    raise AttributeError(f"module 'framework.knowledge' has no attribute {name!r}")
