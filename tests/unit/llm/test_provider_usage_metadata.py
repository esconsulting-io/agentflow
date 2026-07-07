from __future__ import annotations

from types import SimpleNamespace

from framework.llm.litellm_service import _provider_usage_metadata


def test_provider_usage_metadata_preserves_simple_namespace_usage_details():
    usage = SimpleNamespace(
        input_tokens=12,
        input_tokens_details=SimpleNamespace(cached_tokens=7),
    )

    metadata = _provider_usage_metadata(usage)

    assert metadata == {
        "provider_usage": {
            "input_tokens": 12,
            "input_tokens_details": {"cached_tokens": 7},
        }
    }
