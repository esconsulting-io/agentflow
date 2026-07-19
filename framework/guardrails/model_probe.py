"""Reachability probes for tenant-configured guardrail models."""

from __future__ import annotations

import time
from typing import Any

import litellm

from framework.guardrails.constants import (
    GUARDRAIL_IDS,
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
from framework.llm.model_registry import normalize_supported_model_id
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_llm_service import get_tenant_llm_service

logger = get_logger()

_PROBE_USER_TEXT = "What are your store hours?"


async def probe_guardrail_model(*, guardrail_id: str, model: str, tenant: str, policy: str) -> None:
    """Raise ``ValueError`` when the guardrail model cannot be reached for ``tenant``."""
    if guardrail_id not in GUARDRAIL_IDS:
        raise ValueError("guardrail_id is invalid")
    canonical_model = normalize_supported_model_id(model, allow_none=False)
    if canonical_model is None:
        raise ValueError("model is required")
    tenant_service = get_tenant_llm_service()
    try:
        credentials = await tenant_service.resolve_litellm_credentials(tenant, canonical_model)
    except RuntimeError as exc:
        # BYO resolution fails closed in the tenant service. Preserve its
        # actionable configuration error while keeping it on the endpoint's
        # existing validation-error path.
        raise ValueError(redact_text(str(exc))) from None
    params = credentials.params

    install_shared_http_client(litellm)
    started = time.perf_counter()

    try:
        if canonical_model in GUARDRAIL_POLICY_NATIVE_MODELS:
            messages = build_policy_native_messages(policy=policy, user_text=_PROBE_USER_TEXT)
            response_format = build_guardrail_verdict_response_format((guardrail_id,))
            response: Any = await litellm.acompletion(
                model=canonical_model,
                messages=messages,
                temperature=GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
                max_tokens=GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
                timeout=15,
                drop_params=True,
                response_format=response_format,
                **params,
            )
            content = response.choices[0].message.content if getattr(response, "choices", None) else None
            payload = extract_json_object(content)
            if not isinstance(payload, dict) or payload.get("state") not in (0, -1, 1):
                raise ValueError(f"Guardrail model {canonical_model!r} returned an invalid probe verdict")
        else:
            response: Any = await litellm.acompletion(
                model=canonical_model,
                messages=[
                    {"role": "system", "content": policy},
                    {"role": "user", "content": _PROBE_USER_TEXT},
                ],
                temperature=0.0,
                max_tokens=32,
                timeout=15,
                drop_params=True,
                **params,
            )
            if not getattr(response, "choices", None):
                raise ValueError(f"Guardrail model {canonical_model!r} returned an empty probe response")
    except litellm.exceptions.AuthenticationError:
        # LiteLLM may legitimately source platform credentials from standard
        # provider environment variables when ``params`` has no explicit key.
        # Only reject after LiteLLM confirms that those effective credentials
        # are unavailable or invalid, and never surface its credential-bearing
        # exception text.
        raise ValueError(f"Guardrail model {canonical_model!r} credentials were unavailable or rejected") from None

    logger.debug(
        (
            f"Guardrail model probe succeeded for model={canonical_model} "
            f"in {int((time.perf_counter() - started) * 1000)}ms"
        ),
        event="guardrails.model_probe.succeeded",
        data={"model": canonical_model, "tenant": tenant},
    )
