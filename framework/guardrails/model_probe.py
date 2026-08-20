"""Reachability probes for tenant-configured guardrail models."""

from __future__ import annotations

import time
from typing import Any

import litellm

from framework.billing.pricing import get_pricing_version
from framework.budget.providers import tenant_budget_context
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_MODELS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from framework.guardrails.parsing import (
    build_guardrail_verdict_response_format,
    build_policy_native_messages,
    extract_json_object,
)
from framework.llm.http_client import install_shared_http_client
from framework.llm.litellm_service import (
    check_llm_rate_limit,
    mark_provider_budget_attempt_started,
    prepare_chat_provider_budget_attempt,
    record_provider_attempt_failure,
    record_raw_chat_completion_usage,
)
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.security.redaction import redact_text
from framework.services.tenant_llm_service import get_tenant_llm_service

logger = get_logger()

_PROBE_USER_TEXT = "What are your store hours?"


async def probe_guardrail_model(*, guardrail_id: str, model: str, tenant: str, policy: str) -> None:
    """Raise ``ValueError`` when the guardrail model cannot be reached for ``tenant``."""
    from framework.guardrails.definitions import load_guardrail_definitions

    definition = next((item for item in load_guardrail_definitions() if item.slug == guardrail_id), None)
    if definition is None or definition.evaluator_type != "llm":
        raise ValueError("guardrail_id is invalid")
    if model not in definition.allowed_models:
        raise ValueError(f"model is not allowed for guardrail {guardrail_id!r}")
    tenant_service = get_tenant_llm_service()
    try:
        credentials = await tenant_service.resolve_litellm_credentials(tenant, model)
    except RuntimeError as exc:
        # BYO resolution fails closed in the tenant service. Preserve its
        # actionable configuration error while keeping it on the endpoint's
        # existing validation-error path.
        raise ValueError(redact_text(str(exc))) from None
    params = credentials.params

    install_shared_http_client(litellm)
    started = time.perf_counter()
    usage_context = LLMUsageContext(
        agent_name=SYSTEM_USAGE_AGENT_NAME,
        budget_context=tenant_budget_context(tenant),
    )

    response_format: dict[str, Any] | None = None
    try:
        if model in GUARDRAIL_POLICY_NATIVE_MODELS:
            messages = build_policy_native_messages(policy=policy, user_text=_PROBE_USER_TEXT)
            response_format = build_guardrail_verdict_response_format((guardrail_id,))
            temperature = GUARDRAIL_POLICY_NATIVE_TEMPERATURE
            max_tokens = GUARDRAIL_POLICY_NATIVE_MAX_TOKENS
        else:
            messages = [
                {"role": "system", "content": policy},
                {"role": "user", "content": _PROBE_USER_TEXT},
            ]
            temperature = 0.0
            max_tokens = 32

        await check_llm_rate_limit(tenant, context=usage_context)
        usage_event_key = f"guardrail_probe_{guardrail_id}_{time.time_ns()}"
        provider_budget_attempt = await prepare_chat_provider_budget_attempt(
            tenant_id=tenant,
            context=usage_context,
            event_key=usage_event_key,
            requested_model=model,
            resolved_model=model,
            messages=messages,
            tools=None,
            max_output_tokens=max_tokens,
            operation="guardrail_probe",
            service_tier=None,
            pricing_version=get_pricing_version(),
        )
        await mark_provider_budget_attempt_started(provider_budget_attempt)
        try:
            response: Any = await litellm.acompletion(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=15,
                drop_params=True,
                num_retries=0,
                **({"response_format": response_format} if response_format is not None else {}),
                **params,
            )
        except Exception as exc:
            await record_provider_attempt_failure(
                tenant_id=tenant,
                context=usage_context,
                model=model,
                operation="guardrail_probe",
                usage_event_key=usage_event_key,
                provider_budget_attempt=provider_budget_attempt,
                duration_ms=int((time.perf_counter() - started) * 1000),
                error_type=type(exc).__name__,
            )
            raise
        await record_raw_chat_completion_usage(
            tenant_id=tenant,
            context=usage_context,
            model=model,
            response=response,
            duration_ms=int((time.perf_counter() - started) * 1000),
            usage_event_key=usage_event_key,
            provider_budget_attempt=provider_budget_attempt,
        )
        if model in GUARDRAIL_POLICY_NATIVE_MODELS:
            content = response.choices[0].message.content if getattr(response, "choices", None) else None
            payload = extract_json_object(content)
            if not isinstance(payload, dict) or payload.get("state") not in (0, -1, 1):
                raise ValueError(f"Guardrail model {model!r} returned an invalid probe verdict")
        elif not getattr(response, "choices", None):
            raise ValueError(f"Guardrail model {model!r} returned an empty probe response")
    except litellm.exceptions.AuthenticationError:
        # LiteLLM may legitimately source platform credentials from standard
        # provider environment variables when ``params`` has no explicit key.
        # Only reject after LiteLLM confirms that those effective credentials
        # are unavailable or invalid, and never surface its credential-bearing
        # exception text.
        raise ValueError(f"Guardrail model {model!r} credentials were unavailable or rejected") from None

    logger.debug(
        (f"Guardrail model probe succeeded for model={model} in {int((time.perf_counter() - started) * 1000)}ms"),
        event="guardrails.model_probe.succeeded",
        data={"model": model, "tenant": tenant},
    )
