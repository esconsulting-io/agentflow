"""
Knowledge Framework Utilities

This package contains utility modules for the knowledge framework including:
- Error handling utilities
- Metadata manipulation utilities
- Resource management utilities
- Timeout management utilities
"""

from framework.knowledge.internals.error_handling import (
    ErrorCategory,
    ErrorSeverity,
    StructuredError,
    handle_error_gracefully,
    log_structured_error,
    log_structured_error_sync,
)
from framework.knowledge.internals.metadata_utils import LazyMetadataProxy, enrich_metadata_efficiently
from framework.knowledge.internals.resource_utils import ResourceManager, resource_manager
from framework.knowledge.internals.timeout_utils import TimeoutCategory, TimeoutConfig, TimeoutManager, timeout_manager

__all__ = [
    # Error handling
    "ErrorCategory",
    "ErrorSeverity",
    "StructuredError",
    "log_structured_error",
    "log_structured_error_sync",
    "handle_error_gracefully",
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
