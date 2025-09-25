"""
Reasoning Text Extraction Utilities

Utilities for extracting reasoning content from LLM responses across providers.
LiteLLM standardizes reasoning content to consistent field names, so we check
the known standardized fields.
"""

from typing import Any, Dict, List, Optional
import logging

logger = logging.getLogger(__name__)


def extract_reasoning_text(response_chunk: Any, streaming: bool = True) -> Optional[str]:
    """
    Extract reasoning text from LLM response chunk using LiteLLM's standardized format.
    
    LiteLLM standardizes reasoning content across providers:
    - OpenAI: reasoning_text in delta (streaming) 
    - Anthropic: reasoning_content in choice (from thinking tokens)
    - Others: LiteLLM maps to these standard fields
    
    Args:
        response_chunk: LLM response chunk from LiteLLM
        streaming: Whether this is a streaming chunk or complete response
        
    Returns:
        Reasoning text if found, None otherwise
    """
    try:
        # Handle dict format (common in streaming)
        if isinstance(response_chunk, dict):
            return _extract_from_dict(response_chunk, streaming)
        
        # Handle object format (LiteLLM response objects)
        elif hasattr(response_chunk, "choices"):
            return _extract_from_object(response_chunk, streaming)
        
        return None
        
    except Exception as e:
        logger.debug(f"Error extracting reasoning text: {e}")
        return None


def _extract_from_dict(chunk: Dict[str, Any], streaming: bool) -> Optional[str]:
    """Extract reasoning text from dict-format response chunk."""
    choices = chunk.get("choices") or []
    if not choices:
        return None
    
    choice = choices[0]
    
    # Check for Anthropic reasoning_content (LiteLLM standardized field)
    if "reasoning_content" in choice and choice["reasoning_content"]:
        return str(choice["reasoning_content"])
    
    # Check delta for streaming reasoning (OpenAI format)
    if streaming and "delta" in choice:
        delta = choice["delta"]
        if "reasoning_text" in delta and delta["reasoning_text"]:
            return str(delta["reasoning_text"])
    
    # Check message for non-streaming reasoning
    if not streaming and "message" in choice:
        message = choice["message"]
        if "reasoning_text" in message and message["reasoning_text"]:
            return str(message["reasoning_text"])
    
    return None


def _extract_from_object(response_obj: Any, streaming: bool) -> Optional[str]:
    """Extract reasoning text from LiteLLM response object."""
    if not hasattr(response_obj, "choices") or not response_obj.choices:
        return None
    
    choice = response_obj.choices[0]
    
    # Check for LiteLLM's standardized reasoning_content field
    if hasattr(choice, "reasoning_content") and choice.reasoning_content:
        return str(choice.reasoning_content)
    
    # Check thinking_blocks at choice level (Anthropic format via LiteLLM)
    if hasattr(choice, "thinking_blocks") and choice.thinking_blocks:
        blocks = choice.thinking_blocks
        if isinstance(blocks, list) and blocks:
            first_block = blocks[0]
            if isinstance(first_block, dict) and first_block.get("thinking"):
                return str(first_block["thinking"])
    
    # Check delta for streaming reasoning (future OpenAI support via LiteLLM)
    if streaming and hasattr(choice, "delta"):
        delta = choice.delta
        if hasattr(delta, "reasoning_text") and delta.reasoning_text:
            return str(delta.reasoning_text)
    
    # Check message for non-streaming reasoning  
    if not streaming and hasattr(choice, "message"):
        message = choice.message
        if hasattr(message, "reasoning_text") and message.reasoning_text:
            return str(message.reasoning_text)
        
        # Check provider_specific_fields for additional reasoning content
        if hasattr(message, "provider_specific_fields") and message.provider_specific_fields:
            provider_fields = message.provider_specific_fields
            if isinstance(provider_fields, dict):
                # Check for thinking_blocks in provider_specific_fields
                if "thinking_blocks" in provider_fields:
                    blocks = provider_fields["thinking_blocks"]
                    if isinstance(blocks, list) and blocks:
                        first_block = blocks[0]
                        if isinstance(first_block, dict) and first_block.get("thinking"):
                            return str(first_block["thinking"])
    
    return None


def extract_thinking_blocks(response: Any) -> List[Dict[str, Any]]:
    """
    Extract thinking blocks from Anthropic responses via LiteLLM.
    
    LiteLLM provides thinking_blocks for Anthropic models when reasoning_effort is used.
    Other providers may not return thinking blocks.
    
    Args:
        response: Complete LLM response (not streaming chunk)
        
    Returns:
        List of thinking blocks if available, empty list otherwise (graceful fallback)
    """
    try:
        # Handle dict format
        if isinstance(response, dict):
            choices = response.get("choices") or []
            if choices:
                choice = choices[0]
                thinking_blocks = choice.get("thinking_blocks") or []
                return thinking_blocks
        
        # Handle object format
        elif hasattr(response, "choices") and response.choices:
            choice = response.choices[0]
            if hasattr(choice, "thinking_blocks") and choice.thinking_blocks:
                return choice.thinking_blocks
        
        return []
        
    except Exception as e:
        logger.debug(f"Error extracting thinking blocks: {e}")
        return []


def get_reasoning_summary(response: Any) -> Optional[str]:
    """
    Get a summary of reasoning content from any provider response.
    
    This extracts the most relevant reasoning text for display,
    prioritizing concise summaries over full reasoning traces.
    
    Args:
        response: Complete LLM response
        
    Returns:
        Reasoning summary text if available
    """
    try:
        # First try to get reasoning content (main field)
        reasoning_text = extract_reasoning_text(response, streaming=False)
        if reasoning_text:
            # If reasoning is very long, create a summary
            if len(reasoning_text) > 200:
                # Extract first sentence or meaningful chunk
                sentences = reasoning_text.split('. ')
                if sentences:
                    return sentences[0] + '.' if not sentences[0].endswith('.') else sentences[0]
            return reasoning_text
        
        # Fallback: Try to extract from thinking blocks
        thinking_blocks = extract_thinking_blocks(response)
        if thinking_blocks:
            # Get the first thinking block content
            for block in thinking_blocks:
                if isinstance(block, dict) and block.get("thinking"):
                    thinking_content = str(block["thinking"])
                    # Return first meaningful sentence
                    if len(thinking_content) > 200:
                        sentences = thinking_content.split('. ')
                        if sentences:
                            return sentences[0] + '.' if not sentences[0].endswith('.') else sentences[0]
                    return thinking_content
        
        return None
        
    except Exception as e:
        logger.debug(f"Error getting reasoning summary: {e}")
        return None


def get_full_reasoning_content(response: Any) -> Optional[str]:
    """
    Get complete reasoning content from any provider response.
    
    This combines all reasoning sources (reasoning_content, thinking_blocks)
    to provide the full reasoning trace for detailed analysis.
    
    Args:
        response: Complete LLM response
        
    Returns:
        Full reasoning content if available
    """
    try:
        reasoning_parts = []
        
        # Get main reasoning content
        reasoning_text = extract_reasoning_text(response, streaming=False)
        if reasoning_text:
            reasoning_parts.append(reasoning_text)
        
        # Get detailed thinking blocks (Anthropic)
        thinking_blocks = extract_thinking_blocks(response)
        for block in thinking_blocks:
            if isinstance(block, dict) and block.get("thinking"):
                thinking_content = str(block["thinking"])
                if thinking_content not in reasoning_parts:  # Avoid duplicates
                    reasoning_parts.append(thinking_content)
        
        if reasoning_parts:
            return "\n\n".join(reasoning_parts)
        
        return None
        
    except Exception as e:
        logger.debug(f"Error getting full reasoning content: {e}")
        return None


def has_reasoning_content(response: Any) -> bool:
    """
    Check if a response contains any reasoning content.
    
    Args:
        response: LLM response to check
        
    Returns:
        True if reasoning content is available
    """
    try:
        return (
            extract_reasoning_text(response, streaming=False) is not None or
            len(extract_thinking_blocks(response)) > 0
        )
    except Exception:
        return False


def get_provider_from_model(model: str) -> str:
    """
    Extract provider name from model string.
    
    Args:
        model: Model string like "openai/gpt-4o" or "anthropic/claude-3-5-sonnet"
        
    Returns:
        Provider name (e.g., "openai", "anthropic")
    """
    try:
        return model.split("/")[0] if "/" in model else "unknown"
    except Exception:
        return "unknown"


# Convenience functions for specific use cases
def extract_streaming_reasoning(chunk: Any) -> Optional[str]:
    """Extract reasoning text specifically from streaming chunks."""
    return extract_reasoning_text(chunk, streaming=True)


def extract_final_reasoning(response: Any) -> Optional[str]:
    """Extract reasoning text from final/complete response."""
    return extract_reasoning_text(response, streaming=False)


def format_reasoning_for_display(reasoning_text: str, max_summary_length: int = 150) -> Dict[str, str]:
    """
    Format reasoning text for frontend display.
    
    Args:
        reasoning_text: Raw reasoning content
        max_summary_length: Maximum length for summary
        
    Returns:
        Dict with 'summary' and 'full_content' keys
    """
    try:
        if not reasoning_text:
            return {"summary": "", "full_content": ""}
        
        # Create summary if content is long
        if len(reasoning_text) <= max_summary_length:
            return {
                "summary": reasoning_text,
                "full_content": reasoning_text
            }
        
        # Extract meaningful summary (first sentence or logical break)
        sentences = reasoning_text.split('. ')
        summary = sentences[0]
        if not summary.endswith('.'):
            summary += '.'
        
        # Ensure summary isn't too long
        if len(summary) > max_summary_length:
            summary = reasoning_text[:max_summary_length].rsplit(' ', 1)[0] + '...'
        
        return {
            "summary": summary,
            "full_content": reasoning_text
        }
        
    except Exception as e:
        logger.debug(f"Error formatting reasoning for display: {e}")
        return {"summary": reasoning_text[:max_summary_length] + "...", "full_content": reasoning_text}


# Export main functions
__all__ = [
    "extract_reasoning_text",
    "extract_thinking_blocks", 
    "get_reasoning_summary",
    "get_full_reasoning_content",
    "has_reasoning_content",
    "get_provider_from_model",
    "extract_streaming_reasoning",
    "extract_final_reasoning",
    "format_reasoning_for_display",
]
