"""
Framework Knowledge Package

This package provides enhanced knowledge base management with:
- Universal BaseKnowledgeBase interface
- Global KnowledgeBaseRegistry
- UI integration and discovery
- Multi-KB search capabilities
"""

from .base_knowledge_base import BaseKnowledgeBase
from .registry import KnowledgeBaseRegistry

__all__ = [
    'BaseKnowledgeBase',
    'KnowledgeBaseRegistry'
] 