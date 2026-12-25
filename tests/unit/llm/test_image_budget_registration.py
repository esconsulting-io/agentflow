from __future__ import annotations

import copy

import pytest

from agentflow_core.image_formats import PROVIDER_IMAGE_BUDGETS
from agentflow_core.llm.model_registry import (
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    supports_vision,
    validate_model_specs,
)


def test_every_vision_provider_has_an_image_budget() -> None:
    providers = {get_model_provider(model) for model in get_supported_model_ids() if supports_vision(model)}
    assert providers <= set(PROVIDER_IMAGE_BUDGETS)


def test_a_vision_model_from_a_provider_without_an_image_budget_is_refused_at_registration() -> None:
    vision_model = next(model for model in get_supported_model_ids() if supports_vision(model))
    unbudgeted = copy.deepcopy(get_model_spec(vision_model))
    unbudgeted.provider = "azure"
    with pytest.raises(RuntimeError, match="no image budget"):
        validate_model_specs({"azure/vision-test": unbudgeted}, source="Test policy")
