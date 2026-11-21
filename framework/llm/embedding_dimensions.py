"""Native vector dimension of an embedding model, read from LiteLLM model metadata."""

from __future__ import annotations

import contextlib

import litellm

from framework.billing.bedrock_billing_dimensions import BedrockBillingDimensionError, bedrock_pricing_model_id
from framework.llm.usage_helpers import model_cost_candidates


def embedding_model_dimension(model: str) -> int | None:
    """Return the model's native output vector size, or ``None`` when LiteLLM does not publish one."""
    metadata_models = [model]
    if model.startswith(("bedrock/", "bedrock/converse/")):
        with contextlib.suppress(BedrockBillingDimensionError):
            metadata_models.append(bedrock_pricing_model_id(model))
    candidates = dict.fromkeys(
        candidate for metadata_model in metadata_models for candidate in model_cost_candidates(metadata_model)
    )
    for candidate in candidates:
        output_vector_size = litellm.model_cost.get(candidate, {}).get("output_vector_size")
        if isinstance(output_vector_size, int) and output_vector_size > 0:
            return output_vector_size
    return None
