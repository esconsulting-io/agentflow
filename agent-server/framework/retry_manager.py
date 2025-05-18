"""
Framework-wide retry management for consistent retry behavior across components.
Centralizes retry configuration, execution, and error handling for tools and agents.

The RetryManager provides a unified approach to handling retries throughout the agent
framework, addressing several key challenges:

1. Configuration Consistency:
   - Standardizes retry parameters across all components
   - Provides sensible defaults while allowing component-specific overrides
   - Integrates with BaseTool retry configuration attributes

2. Execution Management:
   - Abstracts tenacity integration away from component code
   - Handles complex retry scenarios with different backoff strategies
   - Provides unified tracking of retry attempts

3. Error Handling:
   - Standardizes error reporting through ToolRetryFailedError
   - Preserves original error contexts and stack traces
   - Simplifies debugging of retry-related issues

4. Framework Integration:
   - Used by BaseAgent.call_tool for direct tool execution
   - Integrated with ToolExecutor for conversation-bound tool execution
   - Compatible with sub-agent execution patterns

Usage:
    # Configure retry settings
    retry_config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL_BACKOFF,
        max_retries=3
    )
    
    # Execute function with retry
    result = await RetryManager.execute_with_retry(
        my_async_function,
        retry_config,
        arg1, arg2, keyword=value
    )
"""

import asyncio
import logging
from typing import Any, Callable, List, Optional, Type, TypeVar, Dict, Union, Awaitable

from tenacity import (
    RetryError,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_fixed,
)

from .models import RetryStrategy
from error_handling import ToolExecutionError, ToolRetryFailedError

# Common retry exceptions
from openai import APIConnectionError, APITimeoutError, RateLimitError
import httpx

logger = logging.getLogger(__name__)

# Type variable for generic return type
T = TypeVar('T')

class RetryManager:
    """
    Centralized manager for retry operations across the framework.
    Handles configuration, execution, and error reporting for retry operations.
    """

    @staticmethod
    def configure_retry(
        strategy: RetryStrategy = RetryStrategy.NONE,
        max_retries: int = 3,
        retry_delay: float = 0.5,
        backoff_factor: float = 2.0,
        retry_on_exceptions: List[Type[Exception]] = None,
        max_retry_time: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Create a standardized retry configuration dictionary.
        
        Args:
            strategy: The retry strategy to use (none, fixed, exponential)
            max_retries: Maximum number of retry attempts
            retry_delay: Delay between retries in seconds
            backoff_factor: Multiplier for exponential backoff
            retry_on_exceptions: List of exception types to retry on
            max_retry_time: Maximum time to spend on retries
            
        Returns:
            Dictionary with retry configuration including tenacity decorator
            
        Raises:
            ValueError: If an invalid configuration is provided
        """
        retry_enabled = strategy != RetryStrategy.NONE
        
        # Validate configuration - if retry is enabled, max_retries cannot be None
        if retry_enabled and max_retries is None:
            raise ValueError("max_retries cannot be None when retry is enabled")
        
        max_attempts = max_retries + 1 if retry_enabled else 1
        
        retry_config = {
            "retry_enabled": retry_enabled,
            "max_attempts": max_attempts,
            "strategy": strategy,
            "retry_delay": retry_delay,
            "backoff_factor": backoff_factor,
            "max_retry_time": max_retry_time,
            "stop": stop_after_attempt(max_attempts),
        }
        
        # Configure retry conditions only if retries are enabled
        if retry_enabled:
            # Set up wait strategy based on configuration
            if strategy == RetryStrategy.EXPONENTIAL_BACKOFF:
                retry_config["wait"] = wait_exponential(
                    multiplier=backoff_factor,
                    min=retry_delay,
                    max=max_retry_time or 60.0
                )
            else:  # Fixed delay
                retry_config["wait"] = wait_fixed(retry_delay)
            
            # Set up exception types to retry on
            if retry_on_exceptions:
                retry_config["retry"] = retry_if_exception_type(tuple(retry_on_exceptions))
            else:
                # Default transient errors
                default_retry_exceptions = (
                    APIConnectionError, APITimeoutError, RateLimitError,
                    httpx.TimeoutException, httpx.NetworkError,
                    asyncio.TimeoutError, IOError
                )
                retry_config["retry"] = retry_if_exception_type(default_retry_exceptions)
                retry_config["retry_on_exceptions"] = default_retry_exceptions
            
            # Create tenacity decorator
            retry_decorator = retry(
                stop=retry_config["stop"],
                wait=retry_config["wait"],
                retry=retry_config["retry"],
                reraise=True,
            )
            retry_config["retry_decorator"] = retry_decorator
        else:
            retry_config["retry"] = None
            retry_config["retry_decorator"] = None
            
        return retry_config
    
    @staticmethod
    async def execute_with_retry(
        func: Callable[..., Awaitable[T]],
        retry_config: Dict[str, Any],
        *args: Any,
        **kwargs: Any
    ) -> T:
        """
        Execute an async function with configured retry logic.
        
        Args:
            func: The async function to execute with retry
            retry_config: Configuration dictionary from configure_retry
            *args: Positional arguments to pass to the function
            **kwargs: Keyword arguments to pass to the function
            
        Returns:
            The result of the function, preserving its original return type
            
        Raises:
            ToolRetryFailedError: If all retry attempts fail
            Exception: Any unhandled exception from the function
        """
        if not retry_config["retry_enabled"] or not retry_config["retry_decorator"]:
            # Execute without retry
            return await func(*args, **kwargs)
        
        # Execute with retry
        try:
            @retry_config["retry_decorator"]
            async def retry_wrapper():
                return await func(*args, **kwargs)
                
            return await retry_wrapper()
            
        except RetryError as e:
            # Extract information about the failed attempts
            last_exception = e.last_attempt.exception() if e.last_attempt else None
            attempts = e.last_attempt.attempt_number if e.last_attempt else 0
            
            # Create a dedicated ToolRetryFailedError
            retry_error = ToolRetryFailedError(
                message=f"Operation failed after {attempts} attempt(s)",
                attempts=attempts,
                last_exception=last_exception
            )
            
            logger.error(
                f"Operation failed after {attempts} attempts. Last error: {last_exception}",
                exc_info=False
            )
            
            raise retry_error from e
