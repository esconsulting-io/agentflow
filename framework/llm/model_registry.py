"""
Model registry with context window definitions.
Centralized registry of model specifications including context lengths.
"""

from typing import Dict, Optional
from dataclasses import dataclass


@dataclass
class ModelSpec:
    """Model specification including context window."""
    name: str
    context_window: int
    provider: str
    description: str = ""


# Model registry with context window sizes
# Based on known model specifications as of 2024
MODEL_REGISTRY: Dict[str, ModelSpec] = {
    # OpenAI Models
    "gpt-4o": ModelSpec("GPT-4o", 128000, "openai", "OpenAI's most capable multimodal model"),
    "openai/gpt-4o": ModelSpec("GPT-4o", 128000, "openai", "OpenAI's most capable multimodal model"),
    "gpt-4o-mini": ModelSpec("GPT-4o mini", 128000, "openai", "Faster and more affordable"),
    "openai/gpt-4o-mini": ModelSpec("GPT-4o mini", 128000, "openai", "Faster and more affordable"),
    "gpt-4-turbo": ModelSpec("GPT-4 Turbo", 128000, "openai", "High-performance model with large context"),
    "openai/gpt-4-turbo": ModelSpec("GPT-4 Turbo", 128000, "openai", "High-performance model with large context"),
    "gpt-4": ModelSpec("GPT-4", 8192, "openai", "Reliable and powerful reasoning"),
    "openai/gpt-4": ModelSpec("GPT-4", 8192, "openai", "Reliable and powerful reasoning"),
    "gpt-3.5-turbo": ModelSpec("GPT-3.5 Turbo", 16385, "openai", "Fast and efficient"),
    "openai/gpt-3.5-turbo": ModelSpec("GPT-3.5 Turbo", 16385, "openai", "Fast and efficient"),
    "gpt-o3": ModelSpec("GPT-o3", 200000, "openai", "OpenAI's most advanced reasoning model"),
    "openai/gpt-o3": ModelSpec("GPT-o3", 200000, "openai", "OpenAI's most advanced reasoning model"),
    # OpenAI GPT-5 series
    "gpt-5": ModelSpec("GPT-5", 400000, "openai", "OpenAI's latest flagship model"),
    "openai/gpt-5": ModelSpec("GPT-5", 400000, "openai", "OpenAI's latest flagship model"),
    "gpt-5-mini": ModelSpec("GPT-5 mini", 400000, "openai", "Smaller, cost-optimized GPT-5"),
    "openai/gpt-5-mini": ModelSpec("GPT-5 mini", 400000, "openai", "Smaller, cost-optimized GPT-5"),
    "gpt-5-nano": ModelSpec("GPT-5 nano", 400000, "openai", "Fastest, most efficient GPT-5"),
    "openai/gpt-5-nano": ModelSpec("GPT-5 nano", 400000, "openai", "Fastest, most efficient GPT-5"),
    
    # Anthropic Claude Models  
    "claude-3-5-sonnet-20241022": ModelSpec("Claude 3.5 Sonnet", 200000, "anthropic", "Anthropic's most capable model"),
    "anthropic/claude-3-5-sonnet-20241022": ModelSpec("Claude 3.5 Sonnet", 200000, "anthropic", "Anthropic's most capable model"),
    "claude-3-5-haiku-20241022": ModelSpec("Claude 3.5 Haiku", 200000, "anthropic", "Fast and efficient Claude model"),
    "anthropic/claude-3-5-haiku-20241022": ModelSpec("Claude 3.5 Haiku", 200000, "anthropic", "Fast and efficient Claude model"),
    "claude-sonnet-4-20250514": ModelSpec("Claude Sonnet 4", 200000, "anthropic", "Latest Claude Sonnet model"),
    "anthropic/claude-sonnet-4-20250514": ModelSpec("Claude Sonnet 4", 200000, "anthropic", "Latest Claude Sonnet model"),
    "claude-opus-4-20250522": ModelSpec("Claude Opus 4", 200000, "anthropic", "Claude 4 flagship model"),
    "anthropic/claude-opus-4-20250522": ModelSpec("Claude Opus 4", 200000, "anthropic", "Claude 4 flagship model"),
    "claude-opus-4.1-20250805": ModelSpec("Claude Opus 4.1", 200000, "anthropic", "Claude 4.1 enhanced model"),
    "anthropic/claude-opus-4.1-20250805": ModelSpec("Claude Opus 4.1", 200000, "anthropic", "Claude 4.1 enhanced model"),
    
    # XAI Grok Models
    "grok-beta": ModelSpec("Grok Beta", 100000, "xai", "XAI's conversational AI with real-time knowledge"),
    "xai/grok-beta": ModelSpec("Grok Beta", 100000, "xai", "XAI's conversational AI with real-time knowledge"),
    "grok-3": ModelSpec("Grok 3", 100000, "xai", "XAI's latest model"),
    "xai/grok-3": ModelSpec("Grok 3", 100000, "xai", "XAI's latest model"),
    
    # Google Gemini Models
    "gemini-1.5-pro": ModelSpec("Gemini 1.5 Pro", 2097152, "google", "Google's most capable model"),
    "google/gemini-1.5-pro": ModelSpec("Gemini 1.5 Pro", 2097152, "google", "Google's most capable model"),
    "gemini-1.5-flash": ModelSpec("Gemini 1.5 Flash", 1048576, "google", "Fast and efficient Gemini model"),
    "google/gemini-1.5-flash": ModelSpec("Gemini 1.5 Flash", 1048576, "google", "Fast and efficient Gemini model"),
    
    # Meta Llama Models
    "llama-3.1-70b": ModelSpec("Llama 3.1 70B", 131072, "meta", "Meta's powerful open model"),
    "meta/llama-3.1-70b": ModelSpec("Llama 3.1 70B", 131072, "meta", "Meta's powerful open model"),
    "llama-3.1-8b": ModelSpec("Llama 3.1 8B", 131072, "meta", "Meta's efficient open model"),
    "meta/llama-3.1-8b": ModelSpec("Llama 3.1 8B", 131072, "meta", "Meta's efficient open model"),
}


def get_model_context_window(model: str) -> Optional[int]:
    """
    Get the context window size for a given model.
    
    Args:
        model: Model identifier (e.g., "gpt-4o", "openai/gpt-4o")
        
    Returns:
        Context window size in tokens, or None if model not found
    """
    # Try exact match first
    spec = MODEL_REGISTRY.get(model)
    if spec:
        return spec.context_window
    
    # Try normalized lookup (remove provider prefix)
    if "/" in model:
        normalized = model.split("/", 1)[1]
        spec = MODEL_REGISTRY.get(normalized)
        if spec:
            return spec.context_window
    
    # Try with provider prefix
    for registry_key in MODEL_REGISTRY:
        if "/" not in registry_key and registry_key == model:
            return MODEL_REGISTRY[registry_key].context_window
        elif "/" in registry_key and registry_key.endswith("/" + model):
            return MODEL_REGISTRY[registry_key].context_window
    
    return None


def get_model_spec(model: str) -> Optional[ModelSpec]:
    """
    Get the full model specification for a given model.
    
    Args:
        model: Model identifier
        
    Returns:
        ModelSpec object or None if model not found
    """
    return MODEL_REGISTRY.get(model)


def list_supported_models() -> Dict[str, ModelSpec]:
    """
    Get all supported models and their specifications.
    
    Returns:
        Dictionary of model identifiers to ModelSpec objects
    """
    return MODEL_REGISTRY.copy()