"""
Database module for AgentFlow.

This module provides a unified database interface with support for multiple backends.
"""

from framework.database.base import (
    AttachmentData,
    ConversationData,
    DatabaseConfig,
    DatabaseInterface,
    ExecutionMetricData,
    MessageData,
    ToolCallData,
)
from framework.database.connection import (
    DatabaseSession,
    close_database,
    ensure_database_initialized,
    get_database,
    health_check_database,
    is_database_configured,
)
from framework.database.postgresql import PostgreSQLDatabase

__all__ = [
    # Base classes
    "DatabaseInterface",
    "DatabaseConfig",
    # Data models
    "ConversationData",
    "MessageData",
    "ToolCallData",
    "ExecutionMetricData",
    "AttachmentData",
    # Connection management
    "get_database",
    "close_database",
    "health_check_database",
    "DatabaseSession",
    "ensure_database_initialized",
    "is_database_configured",
    # Implementations
    "PostgreSQLDatabase",
]
