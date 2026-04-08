import pytest

from framework.knowledge.embedders import litellm_embedder as litellm_embedder_module
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

pytestmark = [
    pytest.mark.unit,
]


def test_default_dimension_uses_litellm_model_metadata(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        litellm_embedder_module.litellm,
        "model_cost",
        {"custom-provider/model-x": {"output_vector_size": 2048}},
        raising=False,
    )

    assert LiteLLMEmbedder._default_dimension("custom-provider/model-x") == 2048


def test_default_dimension_resolves_provider_prefixed_model_via_suffix(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        litellm_embedder_module.litellm,
        "model_cost",
        {"amazon.titan-embed-text-v2:0": {"output_vector_size": 1024}},
        raising=False,
    )

    assert LiteLLMEmbedder._default_dimension("bedrock/amazon.titan-embed-text-v2:0") == 1024


def test_default_dimension_titan_v2_fallback_without_metadata(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(litellm_embedder_module.litellm, "model_cost", {}, raising=False)

    assert LiteLLMEmbedder._default_dimension("bedrock/amazon.titan-embed-text-v2:0") == 1024
