"""
Kwargs Building Utilities

This module provides centralized utilities for building kwargs and generating IDs
across the framework. These utilities eliminate code duplication and provide
consistent patterns for handling overrides and ID generation.
"""

import uuid
from typing import Any, Dict, List, Optional, Tuple, Union
from pydantic import BaseModel

from ..logging.enhanced_logger import get_logger

logger = get_logger()


def extract_client_ids(request: BaseModel) -> Tuple[str, str]:
    """
    Extract conversation and message IDs from a client request.
    
    These IDs MUST be provided by the client to maintain proper conversation tracking.
    Missing IDs indicate a client-side issue that should be addressed, not masked.
    
    Args:
        request: Pydantic model with conversation_id and message_id fields
        
    Returns:
        Tuple of (conversation_id, message_id)
        
    Raises:
        ValueError: If required IDs are missing
    """
    conversation_id = getattr(request, 'conversation_id', None)
    message_id = getattr(request, 'message_id', None)
    
    # Fail gracefully if IDs are missing - this indicates a client problem
    if not conversation_id:
        raise ValueError("conversation_id is required but was not provided by client")
    if not message_id:
        raise ValueError("message_id is required but was not provided by client")
    
    return conversation_id, message_id


# Keep the old name for backward compatibility but mark as deprecated
def generate_ids(request: BaseModel, 
                conversation_id_prefix: str = "conv", 
                message_id_prefix: str = "msg") -> Tuple[str, str]:
    """
    DEPRECATED: Use extract_client_ids() instead.
    
    This function name is misleading - we should extract client-provided IDs, not generate them.
    NOTE: This function will now fail if IDs are not provided by the client.
    """
    logger.warning("generate_ids() is deprecated. Use extract_client_ids() instead.")
    return extract_client_ids(request)


def build_overrides(request: BaseModel, 
                   allowed_keys: List[str], 
                   override_suffix: str = "_override") -> Dict[str, Any]:
    """
    Build a dictionary of overrides from a request model.
    
    Args:
        request: Pydantic model with override fields
        allowed_keys: List of keys to check for overrides
        override_suffix: Suffix to append to keys when looking for override fields
        
    Returns:
        Dictionary of override values
    """
    overrides = {}
    
    for key in allowed_keys:
        # Look for the override field (e.g., "model_override")
        override_field = f"{key}{override_suffix}"
        value = getattr(request, override_field, None)
        
        if value is not None:
            overrides[key] = value
    
    return overrides


def build_capability_overrides(request: BaseModel, 
                              capabilities: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Build capability overrides from a request model.
    
    Args:
        request: Pydantic model with capability fields
        capabilities: List of capability names to check for (defaults to standard capabilities)
        
    Returns:
        Dictionary of capability overrides
    """
    if capabilities is None:
        capabilities = [
            'enable_retrieval',
            'enable_planning', 
            'enable_reasoning',
            'enable_reflection'
        ]
    
    overrides = {}
    
    for capability in capabilities:
        value = getattr(request, capability, None)
        if value is not None:
            overrides[capability] = value
    
    return overrides


def build_llm_overrides(request: BaseModel) -> Dict[str, Any]:
    """
    Build LLM-specific overrides from a request model.
    
    Args:
        request: Pydantic model with LLM override fields
        
    Returns:
        Dictionary of LLM overrides with _override suffix preserved
    """
    # Build overrides with full parameter names (keeping _override suffix)
    overrides = {}
    
    # Handle model_override
    if hasattr(request, 'model_override') and request.model_override is not None:
        overrides['model_override'] = request.model_override
    
    # Handle temperature_override  
    if hasattr(request, 'temperature_override') and request.temperature_override is not None:
        overrides['temperature_override'] = request.temperature_override
    
    # Optional generation controls
    if hasattr(request, 'max_tokens_override') and request.max_tokens_override is not None:
        overrides['max_tokens_override'] = request.max_tokens_override
    if hasattr(request, 'top_p_override') and request.top_p_override is not None:
        overrides['top_p_override'] = request.top_p_override
    if hasattr(request, 'frequency_penalty_override') and request.frequency_penalty_override is not None:
        overrides['frequency_penalty_override'] = request.frequency_penalty_override
    if hasattr(request, 'presence_penalty_override') and request.presence_penalty_override is not None:
        overrides['presence_penalty_override'] = request.presence_penalty_override
    
    return overrides


def build_execution_kwargs(request: BaseModel, 
                          include_ids: bool = True,
                          include_llm_overrides: bool = True,
                          include_capabilities: bool = True,
                          additional_overrides: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Build comprehensive execution kwargs from a request model.
    
    Args:
        request: Pydantic model with various override fields
        include_ids: Whether to include conversation_id and message_id
        include_llm_overrides: Whether to include LLM overrides
        include_capabilities: Whether to include capability overrides
        additional_overrides: Additional override keys to include
        
    Returns:
        Dictionary of execution kwargs
    """
    kwargs = {}
    
    # Add IDs if requested
    if include_ids:
        conversation_id, message_id = extract_client_ids(request)
        kwargs['conversation_id'] = conversation_id
        kwargs['message_id'] = message_id
    
    # Add LLM overrides if requested
    if include_llm_overrides:
        llm_overrides = build_llm_overrides(request)
        kwargs.update(llm_overrides)
    
    # Add capability overrides if requested
    if include_capabilities:
        capability_overrides = build_capability_overrides(request)
        kwargs.update(capability_overrides)
    
    # Add additional overrides if provided
    if additional_overrides:
        additional = build_overrides(request, additional_overrides)
        kwargs.update(additional)
    
    # Add other common fields
    for field in ['stream', 'verbose', 'conversation_history', 'max_turns']:
        value = getattr(request, field, None)
        if value is not None:
            kwargs[field] = value
    
    return kwargs


def build_call_id(prefix: str = "call") -> str:
    """
    Generate a unique call ID.
    
    Args:
        prefix: Prefix for the call ID
        
    Returns:
        Unique call ID string
    """
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def extract_override_fields(model_class: BaseModel, 
                           override_suffix: str = "_override") -> List[str]:
    """
    Extract all override field names from a Pydantic model class.
    
    Args:
        model_class: Pydantic model class to inspect
        override_suffix: Suffix to look for in field names
        
    Returns:
        List of base field names that have override variants
    """
    override_fields = []
    
    for field_name in model_class.model_fields.keys():
        if field_name.endswith(override_suffix):
            base_name = field_name[:-len(override_suffix)]
            override_fields.append(base_name)
    
    return override_fields


def apply_overrides_to_config(config: Dict[str, Any], 
                             overrides: Dict[str, Any], 
                             allowed_keys: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Apply overrides to a configuration dictionary.
    
    Args:
        config: Base configuration dictionary
        overrides: Override values to apply
        allowed_keys: Optional list of allowed keys to override (security)
        
    Returns:
        New configuration dictionary with overrides applied
    """
    new_config = config.copy()
    
    for key, value in overrides.items():
        if allowed_keys is None or key in allowed_keys:
            new_config[key] = value
        else:
            logger.warning(f"Ignoring override for disallowed key: {key}")
    
    return new_config


def merge_conversation_history(base_history: Optional[List[Dict[str, Any]]], 
                              additional_history: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """
    Merge conversation histories, handling None values gracefully.
    
    Args:
        base_history: Base conversation history
        additional_history: Additional conversation history to append
        
    Returns:
        Merged conversation history
    """
    result = base_history.copy() if base_history else []
    
    if additional_history:
        result.extend(additional_history)
    
    return result


def build_simple_overrides(**kwargs) -> Dict[str, Any]:
    """
    Build overrides from keyword arguments, filtering out None values.
    
    Args:
        **kwargs: Key-value pairs where None values are filtered out
        
    Returns:
        Dictionary of non-None override values
    """
    return {k: v for k, v in kwargs.items() if v is not None}


def build_llm_overrides_simple(model: Optional[str] = None, 
                              temperature: Optional[float] = None,
                              max_tokens: Optional[int] = None,
                              top_p: Optional[float] = None,
                              frequency_penalty: Optional[float] = None,
                              presence_penalty: Optional[float] = None) -> Dict[str, Any]:
    """
    Build LLM overrides from simple parameters.
    
    Args:
        model: Optional model override
        temperature: Optional temperature override
        
    Returns:
        Dictionary of LLM overrides
    """
    return build_simple_overrides(
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        top_p=top_p,
        frequency_penalty=frequency_penalty,
        presence_penalty=presence_penalty,
    )


def build_capability_overrides_simple(enable_retrieval: Optional[bool] = None,
                                     enable_planning: Optional[bool] = None,
                                     enable_reasoning: Optional[bool] = None,
                                     enable_reflection: Optional[bool] = None) -> Dict[str, Any]:
    """
    Build capability overrides from simple parameters.
    
    Args:
        enable_retrieval: Optional retrieval override
        enable_planning: Optional planning override
        enable_reasoning: Optional reasoning override
        enable_reflection: Optional reflection override
        
    Returns:
        Dictionary of capability overrides
    """
    return build_simple_overrides(
        enable_retrieval=enable_retrieval,
        enable_planning=enable_planning,
        enable_reasoning=enable_reasoning,
        enable_reflection=enable_reflection
    ) 