"""Reachability probes for tenant-configured guardrail models."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import time
from typing import Any

import litellm

from framework.extensions.budget_context import resolve_budget_primary_context
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_MODELS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from framework.guardrails.parsing import (
    build_guardrail_verdict_response_format,
    build_policy_native_messages,
)
from framework.guardrails.prompt_guardrails import _parse_verdict
from framework.llm._prompt_cache import emitted_cache_write_ttl
from framework.llm.http_client import install_shared_http_client
from framework.llm.litellm_service import (
    _provider_request_rate_dimensions,
    _release_budget_reservation_bundle,
    arm_provider_dispatch_accounting,
    attach_provider_request_correlation,
    capture_provider_charge_plan,
    check_and_reserve_tenant_capacity,
    provider_credential_reference,
    provider_rejection_proves_no_spend,
    record_provider_attempt_failure,
    record_raw_chat_completion_usage,
)
from framework.llm.model_registry import supports_json_schema_response_format
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.plugins.contracts import AuthPrincipal
from framework.plugins.registry import DEFAULT_PROVIDER_ID
from framework.security.redaction import redact_text
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.utils.async_tasks import await_cancellation_safe

logger = get_logger()

_PROBE_USER_TEXT = "What are your store hours?"


async def probe_guardrail_model(*, guardrail_id: str, model: str, tenant: str, policy: str) -> None:
    """Raise ``ValueError`` when the guardrail model cannot be reached for ``tenant``."""
    from framework.guardrails.definitions import load_guardrail_definitions

    definition = next((item for item in load_guardrail_definitions() if item.slug == guardrail_id), None)
    if definition is None or definition.evaluator_type != "llm":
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
        budget_context=budget_context,
    )

    response_format = build_guardrail_verdict_response_format()
    try:
        if model in GUARDRAIL_POLICY_NATIVE_MODELS:
            messages = build_policy_native_messages(
                guardrail_id=guardrail_id, policy=policy, user_text=_PROBE_USER_TEXT
            )
            temperature = GUARDRAIL_POLICY_NATIVE_TEMPERATURE
            max_tokens = GUARDRAIL_POLICY_NATIVE_MAX_TOKENS
        else:
            messages = [
                {
                    "role": "system",
                    "content": (
                        f"{policy}\n\nThe active guardrail ID is {json.dumps(guardrail_id)}. "
                        "triggered_guardrail_ids must contain only that ID for a non-clear verdict, "
                        "or be empty for state=0."
                    ),
                },
                {"role": "user", "content": _PROBE_USER_TEXT},
            ]
            temperature = 0.0
            max_tokens = GUARDRAIL_POLICY_NATIVE_MAX_TOKENS

        provider_kwargs = dict(params)
        if response_format is not None:
            provider_kwargs["response_format"] = response_format
        charge_plan = await capture_provider_charge_plan(
            model=model,
            operation="chat_completion",
            credentials=credentials,
            effective_at=datetime.now(timezone.utc),
            request_dimensions=_provider_request_rate_dimensions(
                model=model,
                params=provider_kwargs,
                service_tier=None,
            ),
            requested_cache_write_ttl=emitted_cache_write_ttl(messages),
            tenant_id=tenant,
        )
        budget_reservations = await check_and_reserve_tenant_capacity(
            tenant,
            context=usage_context,
        )
        usage_event_key = f"guardrail_probe_{guardrail_id}_{time.time_ns()}"
        provider_request_id = attach_provider_request_correlation(provider_kwargs, model)
        provider_dispatch_attempt = None
        provider_started = False
        try:
            provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                context=usage_context,
                tenant_id=tenant,
                model=model,
                usage_event_key=usage_event_key,
                budget_reservations=budget_reservations,
                operation="chat_completion",
                provider_request_id=provider_request_id,
                charge_plan=charge_plan,
                request_params={
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    **provider_kwargs,
                },
            )
            provider_started = True
            response: Any = await litellm.acompletion(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=15,
                drop_params=True,
                num_retries=0,
                **provider_kwargs,
            )
        except (asyncio.CancelledError, Exception) as exc:
            accounting = record_provider_attempt_failure(
                tenant_id=tenant,
                context=usage_context,
                model=model,
                operation="guardrail_probe",
                usage_event_key=usage_event_key,
                budget_reservations=budget_reservations,
                provider_dispatch_attempt=provider_dispatch_attempt,
                provider_started=provider_started,
                no_spend_proven=provider_rejection_proves_no_spend(exc),
                provider_request_id=provider_request_id,
                duration_ms=int((time.perf_counter() - started) * 1000),
                error_type=type(exc).__name__,
            )
            if isinstance(exc, asyncio.CancelledError):
                await await_cancellation_safe(accounting)
            else:
                await accounting
            raise
        else:
            await await_cancellation_safe(
                record_raw_chat_completion_usage(
                    tenant_id=tenant,
                    context=usage_context,
                    model=model,
                    response=response,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    usage_event_key=usage_event_key,
                    budget_reservations=budget_reservations,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    credential_version_reference=provider_credential_reference(provider_kwargs),
                    charge_plan=charge_plan,
                )
            )
        finally:
            await _release_budget_reservation_bundle(
                budget_reservations,
                model=model,
                operation="guardrail_probe",
                raise_on_exhaustion=False,
            )
        if not getattr(response, "choices", None):
            raise ValueError(f"Guardrail model {model!r} returned an empty probe response")
        content = response.choices[0].message.content
        try:
            _parse_verdict(content, (guardrail_id,))
        except ValueError:
            raise ValueError(f"Guardrail model {model!r} returned an invalid probe verdict") from None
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
