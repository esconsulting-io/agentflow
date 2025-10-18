"""
Standardized exception handling for the knowledge base system.

This module provides consistent error types and handling patterns across
all knowledge base components, extending the framework's error handling.
"""

from typing import Any

from config.error_handling import FrameworkError
from framework.logging.enhanced_logger import get_logger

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

    def get_recovery_suggestions(self) -> list[str]:
        """Get specific recovery suggestions for search errors."""
        suggestions = []

        if self.search_type == "hybrid":
            suggestions.append("Try using 'semantic' or 'keyword' search instead")

        if "threshold" in self.message.lower():
            suggestions.append("Try lowering the similarity threshold")
            suggestions.append("Use 'permissive' search quality preset")

        if "timeout" in self.message.lower():
            suggestions.append("Reduce the number of results requested")
            suggestions.append("Simplify the search query")

        if not suggestions:
            suggestions.append("Check knowledge base initialization status")
            suggestions.append("Verify search parameters are valid")

        return suggestions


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

    def get_recovery_suggestions(self) -> list[str]:
        """Get specific recovery suggestions for indexing errors."""
        suggestions = []

        if self.document_path:
            suggestions.append(f"Verify document exists: {self.document_path}")
            suggestions.append("Check file permissions and format")

        if "memory" in self.message.lower():
            suggestions.append("Process documents in smaller batches")
            suggestions.append("Reduce chunk size in configuration")

        if "embedding" in self.message.lower():
            suggestions.append("Check embedding service availability")
            suggestions.append("Verify API keys and configuration")

        suggestions.append("Check document format compatibility")
        return suggestions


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

    def get_recovery_suggestions(self) -> list[str]:
        """Get specific recovery suggestions for chunking errors."""
        suggestions = []

        if self.chunking_strategy == "semantic":
            suggestions.append("Try 'recursive' chunking strategy as fallback")
            suggestions.append("Check embedding service availability")

        if "token" in self.message.lower():
            suggestions.append("Switch to character-based chunking")
            suggestions.append("Verify tokenizer installation (tiktoken)")

        if self.document_path:
            suggestions.append(f"Check document format: {self.document_path}")
            suggestions.append("Try processing with different chunking preset")

        return suggestions


class EmbeddingError(KnowledgeBaseError):
    """Exception raised when embedding generation fails."""

    def __init__(
        self,
        message: str,
        embedder_type: str | None = None,
        text_length: int | None = None,
        model_name: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool = True,
    ):
        super().__init__(message, details, operation="embedding")
        self.embedder_type = embedder_type
        self.text_length = text_length
        self.model_name = model_name
        self.retryable = retryable

    def get_recovery_suggestions(self) -> list[str]:
        """Get specific recovery suggestions for embedding errors."""
        suggestions = []

        if self.text_length and self.text_length > 8000:
            suggestions.append("Split text into smaller chunks")
            suggestions.append("Reduce chunk size in configuration")

        if "api" in self.message.lower() or "key" in self.message.lower():
            suggestions.append("Verify API key configuration")
            suggestions.append("Check service availability")
            suggestions.append("Try alternative embedding model")

        if "rate" in self.message.lower() or "quota" in self.message.lower():
            suggestions.append("Implement rate limiting")
            suggestions.append("Process in smaller batches")

        if self.embedder_type == "openai":
            suggestions.append("Try SentenceTransformer embedder as fallback")

        return suggestions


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

    def get_recovery_suggestions(self) -> list[str]:
        """Get specific recovery suggestions for vector DB errors."""
        suggestions = []

        if "index" in self.message.lower():
            suggestions.append("Rebuild the vector database index")
            suggestions.append("Check index file permissions")

        if "dimension" in self.message.lower():
            suggestions.append("Verify embedding model consistency")
            suggestions.append("Clear and rebuild the index")

        if self.db_type == "chroma":
            suggestions.append("Check ChromaDB installation and version")
            suggestions.append("Try FAISS as alternative vector database")
        elif self.db_type == "faiss":
            suggestions.append("Check FAISS installation")
            suggestions.append("Try ChromaDB as alternative vector database")

        suggestions.append("Check available disk space and memory")
        return suggestions


class ConfigurationError(KnowledgeBaseError):
    """Exception raised when configuration is invalid."""

    def __init__(
        self,
        message: str,
        config_key: str | None = None,
        config_value: Any | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, details, operation="configuration")
        self.config_key = config_key
        self.config_value = config_value

    def get_recovery_suggestions(self) -> list[str]:
        """Get specific recovery suggestions for configuration errors."""
        suggestions = []

        if self.config_key:
            suggestions.append(f"Check configuration key: {self.config_key}")
            suggestions.append("Use configuration validation functions")

        suggestions.append("Review configuration documentation")
        suggestions.append("Use predefined configuration presets")
        suggestions.append("Check YAML configuration file syntax")

        return suggestions
