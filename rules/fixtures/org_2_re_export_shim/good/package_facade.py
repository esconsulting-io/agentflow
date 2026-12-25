# path: agentflow_core/knowledge_bases/__init__.py
"""The package facade is the package's API."""

from agentflow_core.knowledge_bases.catalog import KnowledgeBase as KnowledgeBase, get_knowledge_base

__all__ = ["KnowledgeBase", "get_knowledge_base"]
