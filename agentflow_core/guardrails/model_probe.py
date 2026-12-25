"""Reachability probes for tenant-configured guardrail models."""

from __future__ import annotations

import time

from agentflow_core.budget.contributed_context import resolve_budget_primary_context
from agentflow_core.config.settings import DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_MODELS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from agentflow_core.guardrails.definition import GuardrailStage, is_custom_guardrail_slug
from agentflow_core.guardrails.definitions import get_guardrail_definition
from agentflow_core.guardrails.llm_evaluator import (
    STRUCTURED_GUARDRAIL_MAX_TOKENS,
    call_guardrail_model,
    parse_guardrail_verdict,
)
from agentflow_core.guardrails.parsing import (
    build_guardrail_verdict_response_format,
    build_policy_native_messages,
    build_structured_guardrail_messages,
)
from agentflow_core.llm.model_registry import supports_json_schema_response_format
from agentflow_core.llm.providers.errors import sdk_authentication_errors
from agentflow_core.llm.tenant_resolver import tenant_model_resolver as get_tenant_llm_service
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.plugins.contracts import AuthPrincipal
from agentflow_core.plugins.registry import DEFAULT_PROVIDER_ID
from agentflow_core.security.redaction import redact_text

logger = get_logger()

_PROBE_USER_TEXT = "What are your store hours?"


async def probe_guardrail_model(
    *, guardrail_id: str, model: str, tenant: str, policy: str, custom_stage: GuardrailStage | None = None
) -> None:
    """Raise ``ValueError`` when the guardrail model cannot return a valid verdict for ``tenant``.

    The probe sends the runtime evaluator's messages, temperature, token limit and reasoning through the same
    guardrail model call, funded by the tenant's configured funder.
    """

    definition = get_guardrail_definition(guardrail_id)
    if definition is not None:
        stage = definition.stage
    elif custom_stage is not None and is_custom_guardrail_slug(guardrail_id):
        stage = custom_stage
    else:
        raise ValueError("guardrail_id is invalid")
    if not supports_json_schema_response_format(model):
        raise ValueError(f"Guardrail model {model!r} must support strict JSON-schema responses")
    # A settings probe belongs to the tenant, not the caller's selected account.
    # Resolve its configured funder explicitly; ambient chat funding is unrelated.
    budget_context = await resolve_budget_primary_context(
        principal=AuthPrincipal(
            provider=DEFAULT_PROVIDER_ID,
            issuer="agentflow-guardrail-probe",
            subject=SYSTEM_USAGE_AGENT_NAME,
            principal_type="service",
            tenant_name=tenant,
        ),
        tenant_name=tenant,
        scope_path=None,
    )
    try:
        await get_tenant_llm_service().resolve_litellm_credentials(tenant, model)
    except RuntimeError as exc:
        # BYO resolution fails closed in the tenant service with an actionable configuration error.
        raise ValueError(redact_text(str(exc))) from None
    if model in GUARDRAIL_POLICY_NATIVE_MODELS:
        messages = build_policy_native_messages(guardrail_id=guardrail_id, policy=policy, user_text=_PROBE_USER_TEXT)
        temperature: float | None = GUARDRAIL_POLICY_NATIVE_TEMPERATURE
        max_tokens = GUARDRAIL_POLICY_NATIVE_MAX_TOKENS
    else:
        messages = build_structured_guardrail_messages(
            policies={guardrail_id: policy},
            content_stage=stage,
            user_text=_PROBE_USER_TEXT,
        )
        temperature = None
        max_tokens = STRUCTURED_GUARDRAIL_MAX_TOKENS

    started = time.perf_counter()
    try:
        response = await call_guardrail_model(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=build_guardrail_verdict_response_format(),
            tenant=tenant,
            usage_context=LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME, budget_context=budget_context),
            request_timeout=DEFAULT_GUARDRAIL_REQUEST_TIMEOUT,
        )
    except sdk_authentication_errors():
        # Never surface the provider's credential-bearing exception text.
        raise ValueError(f"Guardrail model {model!r} credentials were unavailable or rejected") from None
    try:
        parse_guardrail_verdict(response.content, (guardrail_id,))
    except ValueError:
        raise ValueError(f"Guardrail model {model!r} returned an invalid probe verdict") from None

    logger.debug(
        f"Guardrail model probe succeeded for model={model} in {int((time.perf_counter() - started) * 1000)}ms",
        event="guardrails.model_probe.succeeded",
        data={"model": model, "tenant": tenant},
    )
