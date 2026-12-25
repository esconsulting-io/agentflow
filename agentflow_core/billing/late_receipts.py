"""Settle unknown provider attempts from immutable later receipt evidence."""

from typing import Any

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.llm.billing.provider_receipts import ProviderCostReceipt
from agentflow_core.llm.billing.provider_usage_pricing import cost_breakdown_for_exact_model
from agentflow_core.llm.billing.usage_recording import record_llm_usage_event


async def settle_unknown_attempt_from_receipt(
    attempt: ProviderDispatchAttempt,
    *,
    dispatch_evidence: dict[str, Any],
    receipt: ProviderCostReceipt,
    observed_model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    reasoning_tokens: int,
    unknown_reason: str,
) -> bool:
    """Settle a dispatched call whose charge was unknown from the provider's own later receipt.

    The call itself still failed from AgentFlow's side, so the usage row keeps
    ``success=False`` and the original unknown reason; only the charge is now exact.
    """
    model = dispatch_evidence["model_name"]
    breakdown, _ = cost_breakdown_for_exact_model(
        model_name=observed_model_name,
        requested_model_name=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=0,
        service_tier=None,
        receipt=receipt,
    )
    assert breakdown is not None  # a receipt-priced model always returns its breakdown
    return await record_llm_usage_event(
        tenant_id=attempt.tenant_id,
        context=None,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=0,
        reasoning_tokens=reasoning_tokens,
        input_cost_usd=breakdown["input_cost_usd"],
        output_cost_usd=breakdown["output_cost_usd"],
        cached_cost_usd=breakdown["cached_cost_usd"],
        cache_write_cost_usd=breakdown["cache_write_cost_usd"],
        total_cost_usd=breakdown["total_cost_usd"],
        pricing_version=breakdown["pricing_version"],
        pricing_basis=breakdown["pricing_basis"],
        usage_event_key=attempt.usage_event_key,
        success=False,
        error_type=unknown_reason,
        metadata={"operation": dispatch_evidence["operation"], "charge_resolved_by": receipt.source},
        provider_dispatch_attempt=attempt,
        execution_charge=breakdown["execution_charge"],
        installation_id=dispatch_evidence["installation_id"],
        billing_scope_id=dispatch_evidence["billing_scope_id"],
        credential_version_id=dispatch_evidence["credential_version_id"],
        billing_provider=dispatch_evidence["provider"],
        requested_model_name=dispatch_evidence["requested_model_name"],
        resolved_model_name=dispatch_evidence["resolved_model_name"],
    )
