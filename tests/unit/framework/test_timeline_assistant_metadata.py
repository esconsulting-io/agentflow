from types import SimpleNamespace

import pytest

from agentflow_core.app.conversations import timeline_service
from agentflow_core.app.conversations.timeline_service import _terminal_outcome_metadata
from agentflow_core.billing import assistant_metadata
from agentflow_core.billing.assistant_metadata import build_assistant_metadata
from agentflow_core.context_usage import DEBUG_CAPTURE_METRIC_KEY


@pytest.mark.parametrize(
    "stored,output,expected",
    [
        (
            {"error_message": "Failed"},
            {"private_provider_debug": "Unrelated output"},
            {
                "error_message": "We couldn't complete your request. Please try again.",
                "error_category": "internal_error",
                "error_source": "agentflow",
                "retryable": True,
            },
        ),
        (
            {"error_type": "PermissionDenied", "error_message": "Denied"},
            {"error_type": "MCP_AUTH_REQUIRED", "error_message": "Connect", "details": {"server_id": "other"}},
            {
                "error_type": "PermissionDenied",
                "error_message": "We couldn't complete your request. Please try again.",
                "error_category": "internal_error",
                "error_source": "agentflow",
                "retryable": True,
            },
        ),
    ],
)
def test_error_projection_does_not_promote_unrelated_output_or_conflicting_errors(stored, output, expected):
    assert timeline_service._execution_error_content(stored, output) == {
        **expected,
        "code": "internal_error",
        "message": expected["error_message"],
    }


def test_terminal_outcome_metadata_drops_invalid_persisted_values(monkeypatch: pytest.MonkeyPatch):
    warnings = []

    def capture_warning(message: str, **kwargs):
        warnings.append((message, kwargs))

    monkeypatch.setattr(timeline_service.logger, "warning", capture_warning)

    assert _terminal_outcome_metadata({"terminal_outcome": "legacy_vendor_value"}) == {}
    assert warnings


def test_build_assistant_metadata_includes_provider_tokens_costs_and_context_usage():
    metric = SimpleNamespace(
        id="metric_call_1",
        conversation_id="conv_1",
        call_id="call_1",
        total_cost=0.037,
        duration_ms=1240,
        custom_metrics={
            DEBUG_CAPTURE_METRIC_KEY: True,
            "primary_provider": "openai",
            "primary_model": "openai/gpt-5.4-mini-2026-08-01",
            "primary_requested_model": "openai/gpt-5.4-mini",
            "primary_resolved_model": "openai/gpt-5.4-mini-2026-07-15",
            "primary_served_model": "openai/gpt-5.4-mini-2026-08-01",
            "primary_input_tokens": 1200,
            "primary_output_tokens": 345,
            "primary_total_tokens": 1545,
            "primary_cache_read_tokens": 100,
            "primary_cache_creation_tokens": 25,
            "primary_input_cost_usd": "0.0100000000000000001",
            "primary_output_cost_usd": "0.0200000000000000002",
            "primary_cached_cost_usd": "0.0030000000000000003",
            "primary_cache_write_cost_usd": "0.0040000000000000004",
            "primary_total_cost_usd": "0.037000000000000001",
            "primary_pricing_basis": {
                "pricing_source": "provider_rate_card",
                "cost_source": "published_rate",
                "rate_card_id": "openai-gpt-5.4-mini-v1",
            },
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 1.207,
            "primary_context_usage_summary": {
                "version": 1,
                "context_window_tokens": 128000,
                "detail_available": True,
                "categories": [{"id": "tools", "label": "Tools", "tokens": 75, "item_count": 3}],
            },
            "primary_context_usage_detail": {
                "version": 1,
                "categories": [
                    {
                        "id": "tools",
                        "label": "Tools",
                        "tokens": 75,
                        "items": [{"content": "raw tool schema text"}],
                    }
                ],
            },
        },
    )

    metadata = build_assistant_metadata(metric, "call_1")

    assert metadata["provider"] == "openai"
    assert metadata["model"] == "openai/gpt-5.4-mini-2026-08-01"
    assert metadata["requested_model"] == "openai/gpt-5.4-mini"
    assert metadata["resolved_model"] == "openai/gpt-5.4-mini-2026-07-15"
    assert metadata["tokens"] == 1545
    assert metadata["input_tokens"] == 1200
    assert metadata["output_tokens"] == 345
    assert metadata["cached_tokens"] == 100
    assert metadata["cache_write_tokens"] == 25
    assert metadata["cost"] == "0.037000000000000001"
    assert metadata["total_cost_usd"] == "0.037000000000000001"
    assert metadata["input_cost_usd"] == "0.0100000000000000001"
    assert metadata["output_cost_usd"] == "0.0200000000000000002"
    assert metadata["cached_cost_usd"] == "0.0030000000000000003"
    assert metadata["cache_write_cost_usd"] == "0.0040000000000000004"
    assert metadata["pricing_basis"]["cost_source"] == "published_rate"
    assert "cost_breakdown" not in metadata
    assert metadata["context_window_size"] == 128000
    assert metadata["context_usage_percentage"] == 1.207
    assert metadata["context_usage"]["input_tokens"] == 1200
    assert metadata["context_usage"]["usage_ratio"] == 1200 / 128000
    assert metadata["context_usage"]["categories"] == [
        {"id": "tools", "label": "Tools", "tokens": 1200, "item_count": 3}
    ]
    assert metadata[DEBUG_CAPTURE_METRIC_KEY] is True
    assert "primary_context_usage_detail" not in metadata


def test_build_assistant_metadata_suppresses_legacy_estimated_costs_and_derives_provider():
    metric = SimpleNamespace(
        id="metric_call_2",
        conversation_id="conv_1",
        call_id="call_2",
        total_cost=0.012,
        duration_ms=900,
        custom_metrics={
            "primary_model": "anthropic/claude-sonnet-4-6",
            "primary_total_tokens": 900,
            "primary_input_cost_usd": 0.003,
            "primary_output_cost_usd": 0.009,
            "primary_cached_cost_usd": 0.0,
            "primary_cache_write_cost_usd": 0.0,
            "primary_total_cost_usd": 0.012,
            "primary_context_window_size": 200000,
            "primary_context_usage_percentage": 0.45,
        },
    )

    metadata = build_assistant_metadata(metric, "call_2")

    assert metadata["provider"] == "anthropic"
    assert metadata["cost"] is None
    assert metadata["total_cost_usd"] is None
    assert metadata["input_cost_usd"] is None
    assert metadata["output_cost_usd"] is None
    assert metadata["cached_cost_usd"] is None
    assert metadata["cache_write_cost_usd"] is None
    assert "pricing_basis" not in metadata
    assert "cost_breakdown" not in metadata


def test_build_assistant_metadata_logs_provider_derivation_miss(monkeypatch: pytest.MonkeyPatch):
    warnings = []

    def capture_warning(message: str, **kwargs):
        warnings.append((message, kwargs))

    monkeypatch.setattr(timeline_service.logger, "warning", capture_warning)
    metric = SimpleNamespace(
        id="metric_call_3",
        conversation_id="conv_1",
        call_id="call_3",
        total_cost=0.01,
        duration_ms=900,
        custom_metrics={
            "primary_model": "custom-model",
            "primary_total_tokens": 900,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )

    metadata = build_assistant_metadata(metric, "call_3")

    assert metadata["provider"] is None
    assert warnings == [
        (
            "Timeline assistant metadata could not derive LLM provider",
            {
                "event": "timeline.assistant_metadata_provider_missing",
                "data": {"call_id": "call_3", "model": "custom-model"},
            },
        )
    ]


def test_build_assistant_metadata_derives_provider_from_model_prefix(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(assistant_metadata, "get_model_provider", lambda _model, default=None: default)
    metric = SimpleNamespace(
        id="metric_call_4",
        conversation_id="conv_1",
        call_id="call_4",
        total_cost=0.01,
        duration_ms=900,
        custom_metrics={
            "primary_model": "custom-provider/custom-model",
            "primary_total_tokens": 900,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )

    metadata = build_assistant_metadata(metric, "call_4")

    assert metadata["provider"] == "custom-provider"


def test_build_assistant_metadata_handles_provider_lookup_failure(monkeypatch: pytest.MonkeyPatch):
    warnings = []

    def raise_lookup_error(_model, default=None):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(assistant_metadata, "get_model_provider", raise_lookup_error)
    monkeypatch.setattr(
        timeline_service.logger,
        "warning",
        lambda message, **kwargs: warnings.append((message, kwargs)),
    )
    metric = SimpleNamespace(
        id="metric_call_5",
        conversation_id="conv_1",
        call_id="call_5",
        total_cost=0.01,
        duration_ms=900,
        custom_metrics={
            "primary_model": "openai/gpt-5.4-mini",
            "primary_total_tokens": 900,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )

    metadata = build_assistant_metadata(metric, "call_5")

    assert metadata["provider"] is None
    assert warnings == [
        (
            "Timeline assistant metadata provider lookup failed",
            {
                "event": "timeline.assistant_metadata_provider_lookup_failed",
                "data": {
                    "call_id": "call_5",
                    "model": "openai/gpt-5.4-mini",
                    "error": "registry unavailable",
                },
                "exc_info": True,
            },
        )
    ]


def test_build_assistant_metadata_rejects_missing_primary_model_without_attribute_error():
    metric = SimpleNamespace(
        id="metric_call_5",
        conversation_id="conv_1",
        call_id="call_5",
        total_cost=0.02,
        duration_ms=900,
        custom_metrics={
            "primary_model": None,
            "primary_total_tokens": 900,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )

    with pytest.raises(ValueError, match="primary_model must be a non-empty string"):
        build_assistant_metadata(metric, "call_5")


def test_build_assistant_metadata_rejects_boolean_numeric_metrics(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        timeline_service.logger,
        "warning",
        lambda message, **kwargs: warnings.append((message, kwargs)),
    )
    metric = SimpleNamespace(
        id="metric_call_5",
        conversation_id="conv_1",
        call_id="call_5",
        total_cost=0.02,
        duration_ms=900,
        custom_metrics={
            "primary_model": "openai/gpt-5.4-mini",
            "primary_total_tokens": True,
            "primary_input_tokens": False,
            "primary_output_tokens": True,
            "primary_cache_read_tokens": False,
            "primary_cache_creation_tokens": True,
            "primary_input_cost_usd": True,
            "primary_output_cost_usd": False,
            "primary_cached_cost_usd": True,
            "primary_cache_write_cost_usd": False,
            "primary_total_cost_usd": True,
            "primary_context_window_size": True,
            "primary_context_usage_percentage": False,
        },
    )

    metadata = build_assistant_metadata(metric, "call_5")

    assert metadata["tokens"] is None
    assert metadata["input_tokens"] is None
    assert metadata["output_tokens"] is None
    assert metadata["cached_tokens"] is None
    assert metadata["cache_write_tokens"] is None
    assert metadata["cost"] is None
    assert metadata["total_cost_usd"] is None
    assert metadata["input_cost_usd"] is None
    assert metadata["output_cost_usd"] is None
    assert metadata["cached_cost_usd"] is None
    assert metadata["cache_write_cost_usd"] is None
    assert metadata["context_window_size"] is None
    assert metadata["context_usage_percentage"] is None
    assert warnings == [
        (
            "Timeline assistant metadata rejected non-numeric LLM metrics",
            {
                "event": "timeline.assistant_metadata_metrics_invalid",
                "data": {
                    "call_id": "call_5",
                    "metrics": [
                        {"metric_key": "primary_total_tokens", "metric_type": "bool"},
                        {"metric_key": "primary_input_tokens", "metric_type": "bool"},
                        {"metric_key": "primary_output_tokens", "metric_type": "bool"},
                        {"metric_key": "primary_cache_read_tokens", "metric_type": "bool"},
                        {"metric_key": "primary_cache_creation_tokens", "metric_type": "bool"},
                        {"metric_key": "primary_total_cost_usd", "metric_type": "bool"},
                        {"metric_key": "primary_input_cost_usd", "metric_type": "bool"},
                        {"metric_key": "primary_output_cost_usd", "metric_type": "bool"},
                        {"metric_key": "primary_cached_cost_usd", "metric_type": "bool"},
                        {"metric_key": "primary_cache_write_cost_usd", "metric_type": "bool"},
                        {"metric_key": "primary_context_window_size", "metric_type": "bool"},
                        {"metric_key": "primary_context_usage_percentage", "metric_type": "bool"},
                    ],
                },
            },
        )
    ]
