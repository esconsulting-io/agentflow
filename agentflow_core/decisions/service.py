"""One paid native decision path for agent tools and workflow requests."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentflow_core.budget.provider_dispatch_attempt import (
    cancel_provider_dispatch_attempt,
    record_provider_dispatch_unknown,
)
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.decisions.models import DecisionItem, DecisionRequest, DecisionResult, validate_answers
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_model_policy
from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.dispatch_admission import arm_provider_dispatch_accounting
from agentflow_core.llm.billing.errors import LLMUsageAccountingError
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_receipts import openrouter_receipt_from_json
from agentflow_core.llm.billing.usage_recording import record_llm_usage_event
from agentflow_core.llm.litellm_service import admit_llm_request
from agentflow_core.llm.model_registry import get_code_model_spec, validate_decision_model_id
from agentflow_core.llm.providers.errors import provider_rejection_proves_no_spend
from agentflow_core.llm.providers.openrouter import request_decision
from agentflow_core.llm.tenant_default_models import TenantProviderConfigurationSnapshot
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_resolver import tenant_model_resolver as get_tenant_llm_service
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.decimal_format import canonical_decimal

logger = get_logger()


class DecisionNotDispatched(RuntimeError):
    """Admission failed before any native provider request was sent."""


class DecisionUsage(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


@dataclass(frozen=True)
class PreparedDecision:
    model: str
    credentials: ResolvedLiteLLMCredentials


async def prepare_decision(request: DecisionRequest, tenant_id: str) -> PreparedDecision:
    """Resolve shared model policy and credentials once for a submission or resumed page."""
    service = get_tenant_llm_service()
    configs, policy, _ = await service.get_model_configuration_snapshot(tenant_id)
    principal = get_auth_principal()
    if principal is None or principal.tenant_name != tenant_id:
        raise ValueError("Decision execution requires the authenticated tenant principal")
    policy = merge_runtime_effective_model_policy(policy, principal)
    model = request.model if request.model is not None else policy.default_decision_model
    if model is None:
        raise ValueError("Choose a decision model or ask an admin to set the workspace decision default")
    validate_decision_model_id(model)
    if not policy.is_model_enabled(model):
        raise ValueError("The decision model is disabled or not allowed in this runtime")
    spec = get_code_model_spec(model)
    if not {question.type for question in request.questions.values()} <= set(spec.decision_question_types):
        raise ValueError("The decision model does not support every question type")
    serialized_questions = {name: question.model_dump(mode="json") for name, question in request.questions.items()}
    if spec.context_window is None:
        raise ValueError("Decision model requires a reviewed context window")
    for item in request.items:
        # Input limits reject oversized requests, rather than truncating decision evidence.
        if (
            len(json.dumps({"state": item.state, "questions": serialized_questions}, ensure_ascii=False).encode())
            > spec.context_window
        ):
            raise ValueError(f"Decision item {item.id!r} exceeds the model input bound")
    credentials = await service.resolve_litellm_credentials(
        tenant_id,
        model,
        credential_mode=policy.mode,
        provider_snapshot=TenantProviderConfigurationSnapshot(tenant_id, tuple(configs)),
    )
    if (
        not credentials.params.get("api_key")
        or not credentials.billing_scope_id
        or not credentials.credential_version_id
    ):
        raise ValueError("OpenRouter credentials and billing identity are required for decisions")
    return PreparedDecision(model, credentials)


async def evaluate_decision_item(
    *,
    item: DecisionItem,
    request: DecisionRequest,
    prepared: PreparedDecision,
    tenant_id: str,
    usage_context: LLMUsageContext,
    usage_event_key: str,
) -> DecisionResult:
    """Admit once, call once and durably settle a charge before exposing any routing value."""
    try:
        await admit_llm_request(tenant_id)
        credentials = prepared.credentials
        model = prepared.model
        if credentials.billing_scope_id is None or credentials.credential_version_id is None:
            raise ValueError("Decision billing identity is unavailable")
        card = code_catalog_rate_card(model=model, provider="openrouter", operation="decision")
        questions = {name: question.model_dump(mode="json") for name, question in request.questions.items()}
        attempt = await arm_provider_dispatch_accounting(
            tenant_id=tenant_id,
            model=model,
            usage_event_key=usage_event_key,
            context=usage_context,
            operation="decision",
            request_params={"state": item.state, "questions": questions},
            charge_plan=ProviderChargePlan(
                installation_id=None,
                billing_scope_id=credentials.billing_scope_id,
                credential_version_id=credentials.credential_version_id,
                provider="openrouter",
                operation="decision",
                effective_at=datetime.now(timezone.utc),
                request_dimensions={},
                rate_card=card,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - This boundary proves no provider call has started.
        raise DecisionNotDispatched(redact_text(str(exc), max_chars=400)) from exc

    async def dispatch():
        provider_error = None
        receipt = None
        content = None
        try:
            content = await request_decision(
                model=model, state=item.state, questions=questions, credentials=credentials.params
            )
            receipt = openrouter_receipt_from_json(content, source="decision_response.usage.cost")
        except Exception as exc:  # noqa: BLE001 - uncertain dispatch retains the hold.
            logger.warning("Decision provider request failed", event="decisions.provider_failed", exc_info=True)
            provider_error = exc
        if receipt is None or content is None:
            if attempt is not None:
                if provider_error is not None and provider_rejection_proves_no_spend(provider_error):
                    await cancel_provider_dispatch_attempt(attempt, any_phase=True)
                    return DecisionResult(
                        id=item.id,
                        status="failed",
                        model=model,
                        error=redact_text(str(provider_error), max_chars=400),
                        retryable=True,
                    )
                await record_provider_dispatch_unknown(attempt, reason="decision_receipt_missing")
            return DecisionResult(
                id=item.id,
                status="submission_unknown",
                model=model,
                error="Provider outcome is uncertain; do not resubmit this item automatically",
            )
        payload = json.loads(content)
        usage = None
        answers = {}
        error = None
        try:
            usage = DecisionUsage.model_validate(payload.get("usage"))
            if not isinstance(payload.get("model"), str) or not payload["model"]:
                raise ValueError("Decision provider omitted the served model")
            answers = validate_answers(payload.get("answers"), request.questions)
        except (ValidationError, ValueError) as exc:
            error = redact_text(str(exc), max_chars=400)
        charge = ExecutionCharge(
            source="provider_receipt",
            source_reference=receipt.reference or receipt.source,
            total=receipt.total_cost_usd,
            lines=(
                BillableLineItem(
                    meter="provider_request_total",
                    quantity=Decimal(1),
                    unit="request",
                    unit_size=Decimal(1),
                    unit_price=receipt.total_cost_usd,
                    amount=receipt.total_cost_usd,
                    dimensions={"model_name": model, "provider": "openrouter"},
                ),
            ),
        )
        recorded = await record_llm_usage_event(
            tenant_id=tenant_id,
            context=usage_context,
            model=model,
            input_tokens=usage.input_tokens if usage is not None else 0,
            output_tokens=usage.output_tokens if usage is not None else 0,
            cached_tokens=0,
            cache_write_tokens=0,
            total_cost_usd=receipt.total_cost_usd,
            success=error is None,
            error_type="DecisionResponseInvalid" if error is not None else None,
            pricing_version=f"provider-receipt:{receipt.source}",
            execution_charge=charge,
            usage_event_key=usage_event_key,
            provider_dispatch_attempt=attempt,
            installation_id=None,
            billing_scope_id=credentials.billing_scope_id,
            credential_version_id=credentials.credential_version_id,
            billing_provider="openrouter",
            requested_model_name=model,
            resolved_model_name=model,
            served_model_name=payload.get("model") if isinstance(payload.get("model"), str) else None,
            metadata={
                "operation": "decision",
                "item_id": item.id,
                "provider_request_id": receipt.reference,
                "token_usage_unknown": usage is None,
            },
        )
        if not recorded:
            raise LLMUsageAccountingError("Decision spend could not be durably recorded")
        return DecisionResult(
            id=item.id,
            model=payload.get("model") if isinstance(payload.get("model"), str) and payload["model"] else None,
            provider_request_id=receipt.reference,
            status="failed"
            if error is not None
            else "refused"
            if any(a.type == "refusal" for a in answers.values())
            else "succeeded",
            answers=answers,
            error=error,
            cost_usd=canonical_decimal(receipt.total_cost_usd),
            input_tokens=usage.input_tokens if usage is not None else None,
            output_tokens=usage.output_tokens if usage is not None else None,
        )

    return await await_cancellation_safe(dispatch())
