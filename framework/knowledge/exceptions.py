"""
Standardized exception handling for the knowledge base system.

This module provides consistent error types and handling patterns across
all knowledge base components, extending the framework's error handling.
"""

from typing import Dict, Any, Optional, List, Union
from config.error_handling import FrameworkError, ErrorRecoveryStrategy
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class KnowledgeBaseError(FrameworkError):
    """Base exception for knowledge base operations."""
    
    def __init__(self, 
                 message: str, 
                 details: Optional[Dict[str, Any]] = None,
                 kb_name: Optional[str] = None,
                 operation: Optional[str] = None):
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
    
    def __init__(self, 
                 message: str,
                 query: Optional[str] = None,
                 search_type: Optional[str] = None,
                 kb_name: Optional[str] = None,
                 details: Optional[Dict[str, Any]] = None,
                 retryable: bool = True):
        super().__init__(message, details, kb_name, "search")
        self.query = query
        self.search_type = search_type
        self.retryable = retryable
    
    def get_recovery_suggestions(self) -> List[str]:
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
    
    def __init__(self, 
                 message: str,
                 document_path: Optional[str] = None,
                 document_count: Optional[int] = None,
                 kb_name: Optional[str] = None,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message, details, kb_name, "indexing")
        self.document_path = document_path
        self.document_count = document_count
    
    def get_recovery_suggestions(self) -> List[str]:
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
    
    def __init__(self, 
                 message: str,
                 document_path: Optional[str] = None,
                 chunking_strategy: Optional[str] = None,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message, details, operation="chunking")
        self.document_path = document_path
        self.chunking_strategy = chunking_strategy
    
    def get_recovery_suggestions(self) -> List[str]:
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
    
    def __init__(self, 
                 message: str,
                 embedder_type: Optional[str] = None,
                 text_length: Optional[int] = None,
                 model_name: Optional[str] = None,
                 details: Optional[Dict[str, Any]] = None,
                 retryable: bool = True):
        super().__init__(message, details, operation="embedding")
        self.embedder_type = embedder_type
        self.text_length = text_length
        self.model_name = model_name
        self.retryable = retryable
    
    def get_recovery_suggestions(self) -> List[str]:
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
    
    def __init__(self, 
                 message: str,
                 db_type: Optional[str] = None,
                 operation: Optional[str] = None,
                 details: Optional[Dict[str, Any]] = None,
                 retryable: bool = False):
        super().__init__(message, details, operation=f"vectordb_{operation}" if operation else "vectordb")
        self.db_type = db_type
        self.retryable = retryable
    
    def get_recovery_suggestions(self) -> List[str]:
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
    
    def __init__(self, 
                 message: str,
                 config_key: Optional[str] = None,
                 config_value: Optional[Any] = None,
                 details: Optional[Dict[str, Any]] = None):
        super().__init__(message, details, operation="configuration")
        self.config_key = config_key
        self.config_value = config_value
    
    def get_recovery_suggestions(self) -> List[str]:
        """Get specific recovery suggestions for configuration errors."""
        suggestions = []
        
        if self.config_key:
            suggestions.append(f"Check configuration key: {self.config_key}")
            suggestions.append("Use configuration validation functions")
        
        suggestions.append("Review configuration documentation")
        suggestions.append("Use predefined configuration presets")
        suggestions.append("Check YAML configuration file syntax")
        
        return suggestions


# ============ ERROR HANDLING UTILITIES ============

def handle_knowledge_base_error(func):
    """Decorator for standardized knowledge base error handling."""
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except KnowledgeBaseError:
            # Re-raise knowledge base errors as-is
            raise
        except Exception as e:
            # Convert generic exceptions to knowledge base errors
            operation = getattr(func, "__name__", "unknown")
            kb_error = KnowledgeBaseError(
                message=f"Unexpected error in {operation}: {str(e)}",
                details={"original_error": str(e), "error_type": type(e).__name__},
                operation=operation
            )
            logger.error(f"Converting generic error to KnowledgeBaseError: {e}")
            raise kb_error from e
    return wrapper


async def handle_async_knowledge_base_error(func):
    """Async decorator for standardized knowledge base error handling."""
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except KnowledgeBaseError:
            # Re-raise knowledge base errors as-is
            raise
        except Exception as e:
            # Convert generic exceptions to knowledge base errors
            operation = getattr(func, "__name__", "unknown")
            kb_error = KnowledgeBaseError(
                message=f"Unexpected error in {operation}: {str(e)}",
                details={"original_error": str(e), "error_type": type(e).__name__},
                operation=operation
            )
            logger.error(f"Converting generic error to KnowledgeBaseError: {e}")
            raise kb_error from e
    return wrapper


def log_and_handle_error(error: Exception, 
                        context: Dict[str, Any] = None,
                        level: str = "error") -> Optional[Dict[str, Any]]:
    """
    Centralized error logging and handling for knowledge base operations.
    
    Args:
        error: The exception to handle
        context: Additional context for logging
        level: Logging level ('debug', 'info', 'warning', 'error')
        
    Returns:
        Error information dictionary for API responses
    """
    context = context or {}
    
    # Log the error with context
    log_message = f"{type(error).__name__}: {str(error)}"
    if context:
        log_message += f" | Context: {context}"
    
    log_func = getattr(logger, level, logger.error)
    log_func(log_message)
    
    # If it's a knowledge base error, get recovery suggestions
    if isinstance(error, KnowledgeBaseError):
        suggestions = error.get_recovery_suggestions()
        return {
            "error_type": type(error).__name__,
            "message": str(error),
            "details": error.details,
            "retryable": getattr(error, "retryable", False),
            "recovery_suggestions": suggestions,
            "context": context
        }
    else:
        return {
            "error_type": type(error).__name__,
            "message": str(error),
            "retryable": False,
            "context": context
        }


def create_search_error(query: str, 
                       search_type: str,
                       kb_name: str,
                       original_error: Exception) -> SearchError:
    """Create a standardized search error from an original exception."""
    error_message = f"Search failed for query '{query}' using {search_type} search: {str(original_error)}"
    
    # Determine if the error is retryable
    retryable = not isinstance(original_error, (ValueError, TypeError, ConfigurationError))
    
    return SearchError(
        message=error_message,
        query=query,
        search_type=search_type,
        kb_name=kb_name,
        details={
            "original_error": str(original_error),
            "original_error_type": type(original_error).__name__
        },
        retryable=retryable
    )


def create_indexing_error(operation: str,
                         document_path: str = None,
                         kb_name: str = None,
                         original_error: Exception = None) -> IndexingError:
    """Create a standardized indexing error."""
    if original_error:
        error_message = f"Indexing {operation} failed: {str(original_error)}"
        details = {
            "original_error": str(original_error),
            "original_error_type": type(original_error).__name__
        }
    else:
        error_message = f"Indexing {operation} failed"
        details = {}
    
    return IndexingError(
        message=error_message,
        document_path=document_path,
        kb_name=kb_name,
        details=details
    )


# ============ RETRY UTILITIES ============

def should_retry_error(error: Exception, attempt: int, max_attempts: int = 3) -> bool:
    """
    Determine if an error should be retried based on error type and attempt count.
    
    Args:
        error: The exception that occurred
        attempt: Current attempt number (1-based)
        max_attempts: Maximum number of attempts allowed
        
    Returns:
        True if the operation should be retried
    """
    if attempt >= max_attempts:
        return False
    
    # Knowledge base errors with retryable flag
    if isinstance(error, KnowledgeBaseError):
        return getattr(error, "retryable", False)
    
    # Network/API errors are generally retryable
    if any(keyword in str(error).lower() for keyword in ["timeout", "connection", "network", "api"]):
        return True
    
    # Resource errors might be retryable
    if any(keyword in str(error).lower() for keyword in ["memory", "resource", "quota"]):
        return True
    
    # Configuration and validation errors are not retryable
    if isinstance(error, (ValueError, TypeError, ConfigurationError)):
        return False
    
    return False