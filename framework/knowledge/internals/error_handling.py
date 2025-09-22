"""
Structured error handling utilities for the knowledge framework.

This module provides consistent error handling patterns that allow graceful
degradation while maintaining proper error reporting and debugging capabilities.
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ErrorSeverity(Enum):
    """Error severity levels for structured error handling."""

    CRITICAL = "critical"  # System-breaking errors
    HIGH = "high"  # Feature-breaking errors
    MEDIUM = "medium"  # Degraded functionality
    LOW = "low"  # Minor issues, fully recoverable


class ErrorCategory(Enum):
    """Categories of errors for better classification."""

    NETWORK = "network"
    PARSING = "parsing"
    VALIDATION = "validation"
    RESOURCE = "resource"
    CONFIGURATION = "configuration"
    EXTERNAL_API = "external_api"
    INTERNAL = "internal"


@dataclass
class StructuredError:
    """Structured error information for consistent error handling."""

    message: str
    category: ErrorCategory
    severity: ErrorSeverity
    operation: str
    context: dict[str, Any]
    original_exception: Exception | None = None
    recoverable: bool = True
    suggested_action: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for logging/serialization."""
        return {
            "message": self.message,
            "category": self.category.value,
            "severity": self.severity.value,
            "operation": self.operation,
            "context": self.context,
            "recoverable": self.recoverable,
            "suggested_action": self.suggested_action,
            "original_exception": (
                str(self.original_exception) if self.original_exception else None
            ),
        }


def create_error(
    message: str,
    category: ErrorCategory,
    severity: ErrorSeverity,
    operation: str,
    context: dict[str, Any] | None = None,
    original_exception: Exception | None = None,
    recoverable: bool = True,
    suggested_action: str | None = None,
) -> StructuredError:
    """Create a structured error with proper classification."""
    return StructuredError(
        message=message,
        category=category,
        severity=severity,
        operation=operation,
        context=context or {},
        original_exception=original_exception,
        recoverable=recoverable,
        suggested_action=suggested_action,
    )


def log_structured_error_sync(
    message: str,
    category: ErrorCategory,
    severity: ErrorSeverity,
    operation: str,
    context: dict[str, Any] | None = None,
    original_exception: Exception | None = None,
) -> None:
    """Synchronous version of structured error logging for non-async contexts."""
    structured_error = StructuredError(
        message=message,
        category=category,
        severity=severity,
        operation=operation,
        context=context or {},
        original_exception=original_exception,
        recoverable=True,
    )
    log_structured_error(structured_error)


async def handle_error_gracefully(
    error: Exception,
    operation: str,
    category: ErrorCategory = ErrorCategory.INTERNAL,
    severity: ErrorSeverity = ErrorSeverity.MEDIUM,
    context: dict[str, Any] | None = None,
    fallback_value: T | None = None,
    log_error: bool = True,
) -> T | None:
    """
    Handle errors gracefully with structured logging and optional fallback.

    Args:
        error: The exception that occurred
        operation: Description of the operation that failed
        category: Category of the error
        severity: Severity level of the error
        context: Additional context about the error
        fallback_value: Value to return on error (None means no fallback)
        log_error: Whether to log the error

    Returns:
        fallback_value if provided and recoverable, None otherwise
    """
    structured_error = create_error(
        message=str(error),
        category=category,
        severity=severity,
        operation=operation,
        context=context or {},
        original_exception=error,
        recoverable=fallback_value is not None,
    )

    if log_error:
        log_level = {
            ErrorSeverity.CRITICAL: logging.CRITICAL,
            ErrorSeverity.HIGH: logging.ERROR,
            ErrorSeverity.MEDIUM: logging.WARNING,
            ErrorSeverity.LOW: logging.INFO,
        }[severity]

        logger.log(
            log_level,
            f"Structured error in {operation}: {structured_error.message}",
            extra={"structured_error": structured_error.to_dict()},
        )

    # Return fallback value for recoverable errors
    if fallback_value is not None and structured_error.recoverable:
        logger.info(f"Using fallback value for recoverable error in {operation}")
        return fallback_value

    return None


@asynccontextmanager
async def error_boundary(
    operation: str,
    category: ErrorCategory = ErrorCategory.INTERNAL,
    severity: ErrorSeverity = ErrorSeverity.MEDIUM,
    context: dict[str, Any] | None = None,
    fallback_value: T | None = None,
):
    """
    Async context manager for structured error handling.

    Usage:
        async with error_boundary("database_operation", fallback_value=[]):
            result = await db.query()
            return result
    """
    try:
        yield
    except Exception as e:
        await handle_error_gracefully(
            error=e,
            operation=operation,
            category=category,
            severity=severity,
            context=context,
            fallback_value=fallback_value,
        )
        # If we have a fallback, the context manager will continue
        # Otherwise, the exception will be re-raised


async def with_error_recovery(
    func: Callable[..., T],
    operation: str,
    max_retries: int = 3,
    backoff_factor: float = 1.5,
    category: ErrorCategory = ErrorCategory.INTERNAL,
    severity: ErrorSeverity = ErrorSeverity.MEDIUM,
    context: dict[str, Any] | None = None,
    *args,
    **kwargs,
) -> T | None:
    """
    Execute a function with automatic retry and error recovery.

    Args:
        func: Function to execute
        operation: Description of the operation
        max_retries: Maximum number of retry attempts
        backoff_factor: Exponential backoff multiplier
        category: Error category
        severity: Error severity
        context: Additional context
        *args, **kwargs: Arguments to pass to func

    Returns:
        Function result or None on unrecoverable error
    """
    last_error = None

    for attempt in range(max_retries + 1):
        try:
            if attempt > 0:
                # Exponential backoff
                delay = backoff_factor ** (attempt - 1)
                await asyncio.sleep(delay)
                logger.info(f"Retrying {operation} (attempt {attempt}/{max_retries})")

            return await func(*args, **kwargs)

        except Exception as e:
            last_error = e

            if attempt < max_retries:
                # Log retry attempt
                await handle_error_gracefully(
                    error=e,
                    operation=f"{operation}_attempt_{attempt + 1}",
                    category=category,
                    severity=severity,
                    context=context,
                    fallback_value=None,  # Don't provide fallback during retry
                    log_error=True,
                )
            else:
                # Final attempt failed
                await handle_error_gracefully(
                    error=e,
                    operation=f"{operation}_final_attempt",
                    category=category,
                    severity=ErrorSeverity.HIGH,  # Escalate severity on final failure
                    context=context,
                    fallback_value=None,
                    log_error=True,
                )
                break

    return None


class ErrorMetrics:
    """Simple error metrics collection."""

    def __init__(self):
        self.errors_by_category: dict[ErrorCategory, int] = {}
        self.errors_by_severity: dict[ErrorSeverity, int] = {}
        self.errors_by_operation: dict[str, int] = {}

    def record_error(self, error: StructuredError):
        """Record an error for metrics."""
        self.errors_by_category[error.category] = (
            self.errors_by_category.get(error.category, 0) + 1
        )
        self.errors_by_severity[error.severity] = (
            self.errors_by_severity.get(error.severity, 0) + 1
        )
        self.errors_by_operation[error.operation] = (
            self.errors_by_operation.get(error.operation, 0) + 1
        )

    def get_summary(self) -> dict[str, Any]:
        """Get error metrics summary."""
        return {
            "total_errors": sum(self.errors_by_category.values()),
            "by_category": {k.value: v for k, v in self.errors_by_category.items()},
            "by_severity": {k.value: v for k, v in self.errors_by_severity.items()},
            "by_operation": dict(self.errors_by_operation),
        }


# Global error metrics instance
error_metrics = ErrorMetrics()


def log_structured_error(error: StructuredError):
    """Log a structured error and update metrics."""
    error_metrics.record_error(error)

    log_level = {
        ErrorSeverity.CRITICAL: logging.CRITICAL,
        ErrorSeverity.HIGH: logging.ERROR,
        ErrorSeverity.MEDIUM: logging.WARNING,
        ErrorSeverity.LOW: logging.INFO,
    }[error.severity]

    logger.log(
        log_level,
        f"[{error.category.value}] {error.operation}: {error.message}",
        extra={"structured_error": error.to_dict()},
    )


# Convenience functions for common error patterns
async def handle_network_error(
    error: Exception, operation: str, context: dict[str, Any] | None = None
):
    """Handle network-related errors."""
    return await handle_error_gracefully(
        error=error,
        operation=operation,
        category=ErrorCategory.NETWORK,
        severity=ErrorSeverity.MEDIUM,
        context=context,
    )


async def handle_api_error(
    error: Exception, operation: str, context: dict[str, Any] | None = None
):
    """Handle external API errors."""
    return await handle_error_gracefully(
        error=error,
        operation=operation,
        category=ErrorCategory.EXTERNAL_API,
        severity=ErrorSeverity.HIGH,
        context=context,
    )


async def handle_resource_error(
    error: Exception, operation: str, context: dict[str, Any] | None = None
):
    """Handle resource-related errors (memory, disk, etc.)."""
    return await handle_error_gracefully(
        error=error,
        operation=operation,
        category=ErrorCategory.RESOURCE,
        severity=ErrorSeverity.HIGH,
        context=context,
    )
