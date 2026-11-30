"""Compatibility imports for extensions pinned before the catalog moved into framework.knowledge."""

from framework.knowledge.catalog import (
    KnowledgeBaseCatalogEntry as KnowledgeBase,
    get_knowledge_base as get_knowledge_base,
    list_knowledge_bases as list_knowledge_bases,
)

__all__ = ["KnowledgeBase", "get_knowledge_base", "list_knowledge_bases"]
