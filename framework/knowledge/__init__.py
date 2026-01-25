"""
Knowledge package.
"""

__all__ = [
    "KnowledgeBase",
    "SearchType",
    "Document",
    "BaseKnowledgeSource",
    "BaseEmbedder",
    "BaseVectorDB",
    "BaseReranker",
    "BaseQueryRewriter",
    "BaseQueryProcessor",
    "QueryProcessorResult",
    "QueryProcessorConfig",
    "MultiQueryProcessor",
    "QueryPipeline",
    "ContxtProcessor",
    "ContextualConfig",
    "SentenceTransformerEmbedder",
    "LiteLLMEmbedder",
    "MetadataFilterMixin",
    "ReciprocalRankFusion",
    "HybridSearchMixin",
]


def __getattr__(name: str):
    if name in {
        "BaseEmbedder",
        "BaseKnowledgeSource",
        "BaseQueryRewriter",
        "BaseReranker",
        "BaseVectorDB",
        "Document",
    }:
        from framework.knowledge import base

        return getattr(base, name)

    if name in {"LiteLLMEmbedder", "SentenceTransformerEmbedder"}:
        from framework.knowledge import embedders

        return getattr(embedders, name)

    if name == "KnowledgeBase":
        from framework.knowledge.knowledge_base import KnowledgeBase

        return KnowledgeBase

    if name in {"HybridSearchMixin", "MetadataFilterMixin", "ReciprocalRankFusion"}:
        from framework.knowledge import mixins

        return getattr(mixins, name)

    if name in {"ContextualConfig", "ContxtProcessor"}:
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
