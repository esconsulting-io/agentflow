"""Post-flight accounting shared by the chat-completions and Responses call paths of ``LiteLLMService``.

One ``ProviderRequestLedger`` per request records failed attempts, settles non-stream receipts and records a failed
non-stream request, with the same arguments whichever API style dispatched it.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_usage_pricing import sum_costs
from agentflow_core.llm.providers.errors import provider_rejection_proves_no_spend
from agentflow_core.utils.async_tasks import await_cancellation_safe


def attempt_usage_event_key(usage_event_key: str, attempt_number: int) -> str:
    """The first provider attempt keeps the request's usage-event key; each retry gets its own."""
    return usage_event_key if attempt_number == 1 else f"{usage_event_key}:retry:{attempt_number}"


@dataclass(frozen=True)
class NonStreamUsage:
    """One settled non-stream receipt, unpacked for metrics and LLMObs."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    reasoning_tokens: int
    total_tokens: int
    input_cost: Any
    usage_input_cost: Any
    output_cost: Any
    cached_cost: Any
    cache_write_cost: Any
    total_cost: Any
    pricing_basis: Any
    cost_model: str
    actual_service_tier: str | None


@dataclass(frozen=True)
class ProviderRequestLedger:
    """Post-flight accounting shared by the chat-completions and Responses call paths for one request."""

    tenant_id: str | None
    context: Any | None
    model: str
    requested_model: str
    operation: str
    service_tier: str | None
    charge_plan: ProviderChargePlan | None
    metadata: Mapping[str, Any]
    request_start: float
    # The caller binds these, so its own module names stay the patch points.
    record_failure: Callable[..., Coroutine[Any, Any, None]]
    record_usage: Callable[..., Coroutine[Any, Any, tuple[Any, Any, str, str | None]]]
    clock: Callable[[], float]

    async def record_attempt_failure(
        self,
        *,
        usage_event_key: str,
        error_type: str,
        stream: bool,
        reasoning_effort: str | None,
        provider_started: bool,
        no_spend_proven: bool,
        provider_dispatch_attempt: ProviderDispatchAttempt | None,
    ) -> None:
        await await_cancellation_safe(
            self.record_failure(
                tenant_id=self.tenant_id,
                context=self.context,
                model=self.model,
                usage_event_key=usage_event_key,
                duration_ms=int((self.clock() - self.request_start) * 1000),
                error_type=error_type,
                operation=self.operation,
                stream=stream,
                reasoning_effort=reasoning_effort,
                provider_started=provider_started,
                no_spend_proven=no_spend_proven,
                provider_dispatch_attempt=provider_dispatch_attempt,
            )
        )

    async def record_unconsumed_stream(
        self,
        *,
        usage_event_key: str,
        reasoning_effort: str | None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None,
    ) -> None:
        await self.record_attempt_failure(
            usage_event_key=usage_event_key,
            error_type="StreamNotConsumed",
            stream=True,
            reasoning_effort=reasoning_effort,
            provider_started=True,
            no_spend_proven=False,
            provider_dispatch_attempt=provider_dispatch_attempt,
        )

    async def settle_receipt(
        self,
        response: Any,
        *,
        duration_ms: int,
        usage_event_key: str,
        provider_dispatch_attempt: ProviderDispatchAttempt | None,
    ) -> NonStreamUsage:
        tokens, breakdown, cost_model, actual_service_tier = await await_cancellation_safe(
            self.record_usage(
                tenant_id=self.tenant_id,
                context=self.context,
                model=self.model,
                response=response,
                duration_ms=duration_ms,
                usage_event_key=usage_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
                charge_plan=self.charge_plan,
                operation=self.operation,
                requested_model_name=self.requested_model,
                resolved_model_name=self.model,
                requested_service_tier=self.service_tier,
                metadata=self.metadata,
            )
        )
        return NonStreamUsage(
            input_tokens=tokens.input_tokens,
            output_tokens=tokens.output_tokens,
            cache_read_tokens=tokens.cache_read_tokens,
            cache_creation_tokens=tokens.cache_creation_tokens,
            reasoning_tokens=tokens.reasoning_tokens,
            total_tokens=tokens.input_tokens + tokens.output_tokens,
            input_cost=sum_costs(
                breakdown["input_cost_usd"], breakdown["cached_cost_usd"], breakdown["cache_write_cost_usd"]
            ),
            usage_input_cost=breakdown["input_cost_usd"],
            output_cost=breakdown["output_cost_usd"],
            cached_cost=breakdown["cached_cost_usd"],
            cache_write_cost=breakdown["cache_write_cost_usd"],
            total_cost=breakdown["total_cost_usd"],
            pricing_basis=breakdown["pricing_basis"],
            cost_model=cost_model,
            actual_service_tier=actual_service_tier,
        )

    async def record_failed_request(
        self,
        error: BaseException,
        *,
        result: Any | None,
        usage_committed: bool,
        provider_started: bool,
        usage_event_key: str,
        provider_dispatch_attempt: ProviderDispatchAttempt | None,
        reasoning_effort: str | None,
    ) -> None:
        """A failed non-stream request: settle a received response as failed, else record the attempt failure."""
        if not usage_committed and result is not None and self.charge_plan is not None:
            await await_cancellation_safe(
                self.record_usage(
                    tenant_id=self.tenant_id,
                    context=self.context,
                    model=self.model,
                    response=result,
                    duration_ms=int((self.clock() - self.request_start) * 1000),
                    usage_event_key=usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    charge_plan=self.charge_plan,
                    success=False,
                    error_type=type(error).__name__,
                    original_error=error,
                    metadata=self.metadata,
                    operation=self.operation,
                    requested_model_name=self.requested_model,
                    resolved_model_name=self.model,
                    requested_service_tier=self.service_tier,
                )
            )
            usage_committed = True
        if not usage_committed:
            await self.record_attempt_failure(
                usage_event_key=usage_event_key,
                error_type=type(error).__name__,
                stream=False,
                reasoning_effort=reasoning_effort,
                provider_started=provider_started,
                no_spend_proven=provider_rejection_proves_no_spend(error),
                provider_dispatch_attempt=provider_dispatch_attempt,
            )
