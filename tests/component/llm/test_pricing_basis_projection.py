from types import SimpleNamespace
from uuid import uuid4

from agentflow_core.app.conversations.timeline_service import build_assistant_metadata
from agentflow_core.llm.billing import provider_usage_pricing
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.models.executable import Event, EventMetadata, ExecutionMetrics
from agentflow_core.streaming.event_json import event_to_public_dict


class _MetricsContext:
    def __init__(self) -> None:
        self.custom_metrics: dict[str, object] = {}

    def add_llm_metrics(self, *_args) -> None:
        return None

    def add_custom_metric(self, key: str, value: object) -> None:
        self.custom_metrics[key] = value


def test_backend_primary_metrics_project_exact_receipt_basis_to_live_and_hydrated_lanes():
    context = _MetricsContext()
    breakdown, failed = provider_usage_pricing.cost_breakdown_for_exact_model(
        model_name="xai/grok-4.3",
        requested_model_name="xai/grok-4-latest",
        input_tokens=1,
        output_tokens=2,
        cached_tokens=0,
        cache_write_tokens=0,
        service_tier=None,
        usage={"cost_in_usd_ticks": 3},
    )
    assert failed is False
    assert breakdown is not None
    pricing_basis = breakdown["pricing_basis"]
    total_cost = breakdown["total_cost_usd"]
    service = LiteLLMService.__new__(LiteLLMService)
    service._record_context_metrics(
        context,
        model="xai/grok-4.3",
        requested_model="xai/grok-4-latest",
        resolved_model="xai/grok-4.3",
        served_model="xai/grok-4.3",
        input_tokens=1,
        output_tokens=2,
        total_tokens=3,
        cost=total_cost,
        reasoning_effort="high",
        label="receipt-projection-test",
        cache_read_tokens=0,
        cache_creation_tokens=0,
        total_cost_usd=total_cost,
        pricing_basis=pricing_basis,
    )

    call_id = str(uuid4())
    public_event = event_to_public_dict(
        Event.end(
            call_id=call_id,
            result="done",
            metrics=ExecutionMetrics(custom_metrics=context.custom_metrics),
            metadata=EventMetadata(content_type="markdown"),
        )
    )
    hydrated_metadata = build_assistant_metadata(
        SimpleNamespace(
            id=str(uuid4()),
            conversation_id=str(uuid4()),
            call_id=call_id,
            total_cost=total_cost,
            duration_ms=12,
            custom_metrics=context.custom_metrics,
        ),
        call_id,
    )

    assert pricing_basis["cost_source"] == "provider_reported_total"
    assert public_event["metadata"]["primary_total_cost_usd"] == "0.0000000003"
    assert public_event["metadata"]["primary_pricing_basis"] == pricing_basis
    assert hydrated_metadata["total_cost_usd"] == "0.0000000003"
    assert hydrated_metadata["pricing_basis"] == pricing_basis
