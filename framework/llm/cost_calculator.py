"""
Cost calculation utilities for LLM interactions.

This module provides accurate cost calculations for different LLM models
based on input/output token usage and current pricing information.
"""

import logging
from typing import Dict, Optional, Any, NamedTuple
from datetime import datetime

logger = logging.getLogger(__name__)

class ModelPricing(NamedTuple):
    """Pricing information for a model."""
    input_price_per_1k: float
    output_price_per_1k: float
    currency: str = "USD"

# Model pricing in USD per 1K tokens (input, output)
# Updated as of 2024 - should be refreshed periodically
MODEL_PRICING: Dict[str, ModelPricing] = {
    # OpenAI GPT-4 family
    "gpt-4": ModelPricing(0.03, 0.06),
    "gpt-4-turbo": ModelPricing(0.01, 0.03),
    "gpt-4-turbo-preview": ModelPricing(0.01, 0.03),
    "gpt-4o": ModelPricing(0.005, 0.015),
    "gpt-4o-mini": ModelPricing(0.00015, 0.0006),
    
    # OpenAI GPT-3.5 family
    "gpt-3.5-turbo": ModelPricing(0.001, 0.002),
    "gpt-3.5-turbo-16k": ModelPricing(0.003, 0.004),
    "gpt-3.5-turbo-0125": ModelPricing(0.0005, 0.0015),
    
    # Anthropic Claude family
    "claude-3-opus": ModelPricing(0.015, 0.075),
    "claude-3-sonnet": ModelPricing(0.003, 0.015),
    "claude-3-haiku": ModelPricing(0.00025, 0.00125),
    "claude-3-5-sonnet": ModelPricing(0.003, 0.015),
    
    # XAI Grok family (estimated pricing - update with actual when available)
    "grok-beta": ModelPricing(0.005, 0.015),  # Similar to GPT-4o pricing
    "grok-2": ModelPricing(0.004, 0.012),
    "grok-3": ModelPricing(0.008, 0.024),     # Assumed higher for newer model
    "grok-4": ModelPricing(0.010, 0.030),    # Premium pricing for latest
    
    # LiteLLM format pricing (provider/model)
    "openai/gpt-4o": ModelPricing(0.005, 0.015),
    "openai/gpt-4o-mini": ModelPricing(0.00015, 0.0006),
    "openai/gpt-4": ModelPricing(0.03, 0.06),
    "openai/gpt-3.5-turbo": ModelPricing(0.001, 0.002),

    # OpenAI GPT-5 series (per 1K tokens)
    "gpt-5": ModelPricing(0.00125, 0.01),
    "openai/gpt-5": ModelPricing(0.00125, 0.01),
    "gpt-5-mini": ModelPricing(0.00025, 0.002),
    "openai/gpt-5-mini": ModelPricing(0.00025, 0.002),
    "gpt-5-nano": ModelPricing(0.00005, 0.0004),
    "openai/gpt-5-nano": ModelPricing(0.00005, 0.0004),
    
    "xai/grok-3-beta": ModelPricing(0.008, 0.024),
    "xai/grok-3-mini-beta": ModelPricing(0.004, 0.012),
    "xai/grok-4": ModelPricing(0.003, 0.015),  # Updated pricing: $3/1M input, $15/1M output
    
    "anthropic/claude-3-5-sonnet-20241022": ModelPricing(0.003, 0.015),
    "anthropic/claude-3-opus-20240229": ModelPricing(0.015, 0.075),
    "anthropic/claude-3-haiku-20240307": ModelPricing(0.00025, 0.00125),
    # Anthropic Claude 4 series
    "claude-sonnet-4-20250514": ModelPricing(0.003, 0.015),
    "anthropic/claude-sonnet-4-20250514": ModelPricing(0.003, 0.015),
    "claude-opus-4-20250522": ModelPricing(0.015, 0.075),
    "anthropic/claude-opus-4-20250522": ModelPricing(0.015, 0.075),
    "claude-opus-4.1-20250805": ModelPricing(0.015, 0.075),
    "anthropic/claude-opus-4.1-20250805": ModelPricing(0.015, 0.075),
    
    # Other models can be added here
    # Google, Groq, etc.
}

class CostCalculator:
    """Efficient cost calculation for LLM interactions."""
    
    def __init__(self, custom_pricing: Optional[Dict[str, ModelPricing]] = None):
        """Initialize with optional custom pricing."""
        self.pricing = MODEL_PRICING.copy()
        if custom_pricing:
            self.pricing.update(custom_pricing)
    
    def get_model_pricing(self, model: str) -> Optional[ModelPricing]:
        """Get pricing info for a model."""
        # Direct lookup
        if model in self.pricing:
            return self.pricing[model]
        
        # Fuzzy matching for model variants
        for pricing_model, pricing in self.pricing.items():
            if model.startswith(pricing_model):
                return pricing
        
        return None
    
    def calculate_cost(
        self, 
        input_tokens: int, 
        output_tokens: int, 
        model: str
    ) -> float:
        """Calculate cost based on token usage and model pricing."""
        pricing = self.get_model_pricing(model)
        if not pricing:
            logger.warning(f"No pricing data available for model '{model}'")
            return 0.0
        
        input_cost = (input_tokens / 1000) * pricing.input_price_per_1k
        output_cost = (output_tokens / 1000) * pricing.output_price_per_1k
        
        return input_cost + output_cost
    
    def calculate_cost_from_messages(
        self,
        messages: list,
        response_tokens: int,
        model: str,
        token_counter=None
    ) -> Dict[str, Any]:
        """Calculate cost from messages and response."""
        # Import here to avoid circular import
        from .token_counter import default_token_counter
        
        counter = token_counter or default_token_counter
        input_tokens = counter.count_message_tokens(messages, model)
        
        total_cost = self.calculate_cost(input_tokens, response_tokens, model)
        
        return {
            "input_tokens": input_tokens,
            "output_tokens": response_tokens,
            "total_tokens": input_tokens + response_tokens,
            "total_cost": total_cost,
            "model": model,
            "timestamp": datetime.utcnow().isoformat()
        }
    
    def estimate_cost(
        self,
        input_text: str,
        estimated_output_tokens: int,
        model: str,
        token_counter=None
    ) -> Dict[str, Any]:
        """Estimate cost before making API call."""
        # Import here to avoid circular import
        from .token_counter import default_token_counter
        
        counter = token_counter or default_token_counter
        input_tokens = counter.count_tokens(input_text, model)
        
        estimated_cost = self.calculate_cost(input_tokens, estimated_output_tokens, model)
        
        return {
            "estimated_input_tokens": input_tokens,
            "estimated_output_tokens": estimated_output_tokens,
            "estimated_total_tokens": input_tokens + estimated_output_tokens,
            "estimated_cost": estimated_cost,
            "model": model
        }
    
    def add_custom_model_pricing(
        self, 
        model: str, 
        input_price_per_1k: float, 
        output_price_per_1k: float
    ):
        """Add custom pricing for a model."""
        self.pricing[model] = ModelPricing(input_price_per_1k, output_price_per_1k)
        logger.info(f"Added custom pricing for model '{model}'")
    
    def get_supported_models(self) -> list:
        """Get list of supported models."""
        return list(self.pricing.keys())
    
    def get_pricing_info(self, model: str) -> Optional[Dict[str, Any]]:
        """Get detailed pricing information for a model."""
        pricing = self.get_model_pricing(model)
        if not pricing:
            return None
        
        return {
            "model": model,
            "input_price_per_1k": pricing.input_price_per_1k,
            "output_price_per_1k": pricing.output_price_per_1k,
            "currency": pricing.currency
        }

# Global instance for convenience
default_cost_calculator = CostCalculator()

# Convenience functions
def calculate_cost(input_tokens: int, output_tokens: int, model: str) -> float:
    """Convenience function for cost calculation."""
    return default_cost_calculator.calculate_cost(input_tokens, output_tokens, model)

def get_model_pricing(model: str) -> Optional[ModelPricing]:
    """Convenience function to get model pricing."""
    return default_cost_calculator.get_model_pricing(model)

def estimate_cost(input_text: str, estimated_output_tokens: int, model: str) -> Dict[str, Any]:
    """Convenience function for cost estimation."""
    return default_cost_calculator.estimate_cost(input_text, estimated_output_tokens, model) 