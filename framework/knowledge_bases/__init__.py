"""
Knowledge base registry.

``list_knowledge_bases(agent_id=...)`` reads the per-tenant ``knowledge_bases``
table joined to the agent's ``agent_knowledge_bases`` junction grants, intersected with the
per-call ``scope`` allowlist.
"""

from framework.knowledge_bases.registry import (
    KnowledgeBase as KnowledgeBase,
    get_knowledge_base as get_knowledge_base,
    list_knowledge_bases as list_knowledge_bases,
)
