# pyright: reportOptionalSubscript=false
"""
Standardized exception handling for the knowledge base system.

This module provides consistent error types and handling patterns across
all knowledge base components, extending the framework's error handling.
"""

from typing import Any

from agentflow_core.exceptions import FrameworkError
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


class KnowledgeBaseError(FrameworkError):
    """Base exception for knowledge base operations."""

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        kb_name: str | None = None,
        operation: str | None = None,
    ):
        super().__init__(message, details)
        self.kb_name = kb_name
        self.operation = operation

    def to_error_info(self):
        """Convert to error info with knowledge base context."""
        error_info = super().to_error_info()
        if self.kb_name:
            error_info.details["kb_name"] = self.kb_name
        if self.operation:
            error_info.details["operation"] = self.operation
        return error_info


class KnowledgeBaseQuarantinedError(KnowledgeBaseError):
    """Raised when an operator attempts to re-enable an ownerless quarantined KB."""


class SearchError(KnowledgeBaseError):
    """Exception raised when search operations fail."""

    def __init__(
        self,
        message: str,
        query: str | None = None,
        search_type: str | None = None,
        kb_name: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool = True,
    ):
        super().__init__(message, details, kb_name, "search")
        self.query = query
        self.search_type = search_type
        self.retryable = retryable


class IndexingError(KnowledgeBaseError):
    """Exception raised when document indexing fails."""

    def __init__(
        self,
        message: str,
        document_path: str | None = None,
        document_count: int | None = None,
        kb_name: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, details, kb_name, "indexing")
        self.document_path = document_path
        self.document_count = document_count


class ZipExtractionError(Exception):
    """Archive validation failed before or during safe extraction."""

    def __init__(self, detail: str, *, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class ChunkingError(KnowledgeBaseError):
    """Exception raised when document chunking fails."""

    def __init__(
        self,
        message: str,
        document_path: str | None = None,
        chunking_strategy: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, details, operation="chunking")
        self.document_path = document_path
        self.chunking_strategy = chunking_strategy


class VectorDBError(KnowledgeBaseError):
    """Exception raised when vector database operations fail."""

    def __init__(
        self,
        message: str,
        db_type: str | None = None,
        operation: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ):
        super().__init__(
            message,
            details,
            operation=f"vectordb_{operation}" if operation else "vectordb",
        )
        self.db_type = db_type
        self.retryable = retryable
