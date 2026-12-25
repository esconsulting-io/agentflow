"""Knowledge base creation and cleanup, with catalog imports for existing extensions."""

from agentflow_core.knowledge.catalog import (
    KnowledgeBaseCatalogEntry as KnowledgeBase,
    get_knowledge_base as get_knowledge_base,
    list_knowledge_bases as list_knowledge_bases,
)

__all__ = ["KnowledgeBase", "get_knowledge_base", "list_knowledge_bases"]
