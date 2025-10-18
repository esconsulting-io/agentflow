"""
Knowledge Framework Utilities

This package contains utility modules for the knowledge framework including:
- Metadata manipulation utilities
- Resource management utilities
- Timeout management utilities
"""

from framework.knowledge.internals.metadata_utils import LazyMetadataProxy, enrich_metadata_efficiently
from framework.knowledge.internals.resource_utils import ResourceManager, resource_manager
from framework.knowledge.internals.timeout_utils import TimeoutCategory, TimeoutConfig, TimeoutManager, timeout_manager

__all__ = [
    # Metadata utilities
    "LazyMetadataProxy",
    "enrich_metadata_efficiently",
    # Resource management
    "resource_manager",
    "ResourceManager",
    # Timeout management
    "timeout_manager",
    "TimeoutManager",
    "TimeoutCategory",
    "TimeoutConfig",
]
