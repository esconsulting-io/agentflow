"""
High-Performance Token Counting using LiteLLM

🚀 PERFORMANCE OPTIMIZED: Uses LiteLLM's built-in token counting instead of tiktoken
- Supports 100+ LLM providers (OpenAI, Anthropic, Google, etc.)
- Much faster than tiktoken for most operations
- No additional dependencies required
- Integrated with our existing LiteLLM service
"""

import logging
from typing import Any

import litellm

from framework.constants import CHARS_PER_TOKEN_ESTIMATE
from .model_registry import get_model_context_window

logger = logging.getLogger(__name__)


class TokenCounter:
    """High-performance token counting using LiteLLM for multi-provider support."""

    def __init__(self, enable_caching: bool = True):
        """
        Initialize LiteLLM-based token counter.
        
        Args:
            enable_caching: Enables internal caching (LiteLLM handles this automatically)
        """
        self.enable_caching = enable_caching
        # LiteLLM handles caching internally, no need for manual cache

    def count_tokens(self, text: str, model: str = "gpt-4") -> int:
        """
        Count tokens in text using LiteLLM's optimized token counting.
        
        🚀 PERFORMANCE: Much faster than tiktoken, supports all providers.
        """
        if not text:
            return 0

        try:
            # Use LiteLLM's optimized token counter
            return litellm.token_counter(model=model, text=text)
        except Exception as e:
            # Fallback to length estimation if LiteLLM token counting fails
            logger.debug(f"LiteLLM token counting failed for model {model}: {e}")
            # Quick estimation: average characters per token (rough but fast)
            return max(1, len(text) // CHARS_PER_TOKEN_ESTIMATE)

    def count_message_tokens(self, messages: list, model: str = "gpt-4") -> int:
        """
        Count tokens in a list of messages using LiteLLM.
        
        🚀 PERFORMANCE: Uses LiteLLM's native message token counting.
        """
        if not messages:
            return 0

        try:
            # Use LiteLLM's optimized message token counter
            return litellm.token_counter(model=model, messages=messages)
        except Exception as e:
            # Fallback to manual counting if needed
            logger.debug(f"LiteLLM message token counting failed for model {model}: {e}")
            
            total_tokens = 0
            for message in messages:
                if isinstance(message, dict):
                    content = str(message.get("content", ""))
                    role = str(message.get("role", ""))
                    # Quick estimation
                    total_tokens += len(content) // CHARS_PER_TOKEN_ESTIMATE + len(role) // CHARS_PER_TOKEN_ESTIMATE + 4
                elif isinstance(message, str):
                    total_tokens += len(message) // CHARS_PER_TOKEN_ESTIMATE
            
            return max(total_tokens, 1)

    def get_token_info(self, text: str, model: str = "gpt-4") -> dict[str, Any]:
        """Get comprehensive token information using LiteLLM."""
        token_count = self.count_tokens(text, model)

        return {
            "token_count": token_count,
            "character_count": len(text),
            "estimated_cost_input": 0.0,  # Will be calculated by CostCalculator
            "model": model,
        }

    def get_context_window_usage(
        self, messages: list, model: str = "gpt-4"
    ) -> tuple[int, int | None, float | None]:
        """
        Calculate context window usage for a conversation using LiteLLM.

        🚀 PERFORMANCE: Uses LiteLLM's optimized token counting.

        Args:
            messages: List of message objects for the conversation
            model: Model identifier to get context window for

        Returns:
            Tuple of (tokens_used, context_window_size, usage_percentage)
            context_window_size and usage_percentage will be None if model not found
        """
        tokens_used = self.count_message_tokens(messages, model)
        context_window = get_model_context_window(model)

        if context_window is None:
            return tokens_used, None, None

        usage_percentage = (tokens_used / context_window) * 100.0
        return tokens_used, context_window, usage_percentage

    def get_context_info(self, messages: list, model: str = "gpt-4") -> dict[str, Any]:
        """
        Get comprehensive context window information using LiteLLM.

        Args:
            messages: List of message objects for the conversation
            model: Model identifier

        Returns:
            Dictionary with context window usage information
        """
        tokens_used, context_window, usage_percentage = self.get_context_window_usage(
            messages, model
        )

        return {
            "tokens_used": tokens_used,
            "context_window_size": context_window,
            "context_usage_percentage": usage_percentage,
            "model": model,
            "has_context_limit": context_window is not None,
        }


# Global instance for convenience  
default_token_counter = TokenCounter()


# 🚀 PERFORMANCE OPTIMIZED: Convenience functions using LiteLLM
def count_tokens(text: str, model: str = "gpt-4") -> int:
    """
    Fast token counting using LiteLLM.
    
    🚀 PERFORMANCE: Replaces slow tiktoken with optimized LiteLLM token counting.
    """
    return default_token_counter.count_tokens(text, model)


def count_message_tokens(messages: list, model: str = "gpt-4") -> int:
    """
    Fast message token counting using LiteLLM.
    
    🚀 PERFORMANCE: Replaces slow tiktoken with optimized LiteLLM token counting.
    """
    return default_token_counter.count_message_tokens(messages, model)
