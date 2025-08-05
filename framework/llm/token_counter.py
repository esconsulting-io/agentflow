"""
Token counting utilities for LLM interactions.

This module provides accurate token counting for different LLM models using tiktoken,
with fallback estimation when tiktoken is not available.
"""

import logging
from typing import Optional, Dict, Any, Tuple

from .model_registry import get_model_context_window

logger = logging.getLogger(__name__)

try:
    import tiktoken  # type: ignore
    TIKTOKEN_AVAILABLE = True
except ImportError:
    TIKTOKEN_AVAILABLE = False
    logger.warning("tiktoken not available. Token counting will use fallback estimation.")

class TokenCounter:
    """Efficient token counting for various LLM models."""
    
    def __init__(self, enable_caching: bool = True):
        self.enable_caching = enable_caching
        self._encoding_cache: Dict[str, Any] = {}
        
    def _get_encoding(self, model: str):
        """Get encoding for model with caching."""
        if not TIKTOKEN_AVAILABLE:
            return None
            
        if self.enable_caching and model in self._encoding_cache:
            return self._encoding_cache[model]
            
        try:
            if model.startswith("gpt-4"):
                encoding = tiktoken.encoding_for_model("gpt-4")
            elif model.startswith("gpt-3.5"):
                encoding = tiktoken.encoding_for_model("gpt-3.5-turbo")
            elif model.startswith("gpt-"):
                # For newer models not in tiktoken, use cl100k_base
                encoding = tiktoken.get_encoding("cl100k_base")
            else:
                # Default for non-OpenAI models
                encoding = tiktoken.get_encoding("cl100k_base")
            
            if self.enable_caching:
                self._encoding_cache[model] = encoding
            
            return encoding
            
        except Exception as e:
            logger.warning(f"Failed to get encoding for model {model}: {e}")
            return None
    
    def count_tokens(self, text: str, model: str = "gpt-4") -> int:
        """Count tokens in text using tiktoken with fallback estimation."""
        if not text:
            return 0
            
        if not TIKTOKEN_AVAILABLE:
            return self._estimate_tokens(text)
        
        encoding = self._get_encoding(model)
        if encoding is None:
            return self._estimate_tokens(text)
        
        try:
            return len(encoding.encode(text))
        except Exception as e:
            logger.warning(f"Token counting failed for model {model}: {e}")
            return self._estimate_tokens(text)
    
    def _estimate_tokens(self, text: str) -> int:
        """Fallback token estimation: ~4 characters per token."""
        return max(1, len(text) // 4)
    
    def count_message_tokens(self, messages: list, model: str = "gpt-4") -> int:
        """Count tokens in a list of messages."""
        total_tokens = 0
        
        for message in messages:
            if isinstance(message, dict):
                # Count tokens in message content
                content = message.get("content", "")
                role = message.get("role", "")
                
                total_tokens += self.count_tokens(content, model)
                total_tokens += self.count_tokens(role, model)
                
                # Add overhead for message formatting (approximate)
                total_tokens += 4  # per message overhead
                
            elif isinstance(message, str):
                total_tokens += self.count_tokens(message, model)
        
        # Add conversation overhead
        total_tokens += 2  # conversation start/end
        
        return total_tokens
    
    def get_token_info(self, text: str, model: str = "gpt-4") -> Dict[str, Any]:
        """Get comprehensive token information."""
        token_count = self.count_tokens(text, model)
        
        return {
            "token_count": token_count,
            "character_count": len(text),
            "estimated_cost_input": 0.0,  # Will be calculated by CostCalculator
            "model": model,
            "tiktoken_available": TIKTOKEN_AVAILABLE
        }
    
    def get_context_window_usage(self, messages: list, model: str = "gpt-4") -> Tuple[int, Optional[int], Optional[float]]:
        """
        Calculate context window usage for a conversation.
        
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
    
    def get_context_info(self, messages: list, model: str = "gpt-4") -> Dict[str, Any]:
        """
        Get comprehensive context window information.
        
        Args:
            messages: List of message objects for the conversation  
            model: Model identifier
            
        Returns:
            Dictionary with context window usage information
        """
        tokens_used, context_window, usage_percentage = self.get_context_window_usage(messages, model)
        
        return {
            "tokens_used": tokens_used,
            "context_window_size": context_window,
            "context_usage_percentage": usage_percentage,
            "model": model,
            "has_context_limit": context_window is not None
        }

# Global instance for convenience
default_token_counter = TokenCounter()

# Convenience functions
def count_tokens(text: str, model: str = "gpt-4") -> int:
    """Convenience function for token counting."""
    return default_token_counter.count_tokens(text, model)

def count_message_tokens(messages: list, model: str = "gpt-4") -> int:
    """Convenience function for message token counting."""
    return default_token_counter.count_message_tokens(messages, model) 