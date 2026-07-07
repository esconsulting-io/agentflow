"""Reachability probes for tenant-configured guardrail models."""

from __future__ import annotations

import time
from typing import Any

import litellm

from framework.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_MODELS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from framework.guardrails.parsing import build_policy_native_messages, extract_json_object
from framework.llm.http_client import install_shared_http_client
from framework.llm.model_registry import get_model_provider, normalize_supported_model_id
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_llm_service import get_tenant_llm_service, openrouter_litellm_params

logger = get_logger()

_PROBE_USER_TEXT = "What are your store hours?"


async def probe_guardrail_model(*, model: str, tenant: str, policy: str) -> None:
    """Raise ``ValueError`` when the guardrail model cannot be reached for ``tenant``."""
    canonical_model = normalize_supported_model_id(model, allow_none=False)
    if canonical_model is None:
        raise ValueError("model is required")
    provider = get_model_provider(canonical_model)
    tenant_service = get_tenant_llm_service()
    api_key = await tenant_service.resolve_api_key(tenant, canonical_model)
    if not api_key:
        raise ValueError(f"No API credentials are configured for guardrail model {canonical_model!r}")

    if provider == OPENROUTER_PROVIDER_ID:
        params: dict[str, Any] = openrouter_litellm_params(api_key)
    else:
        params = {"api_key": api_key}

    install_shared_http_client(litellm)
    started = time.perf_counter()

    if canonical_model in GUARDRAIL_POLICY_NATIVE_MODELS:
        messages = build_policy_native_messages(policy=policy, user_text=_PROBE_USER_TEXT)
        response: Any = await litellm.acompletion(
            model=canonical_model,
            messages=messages,
            temperature=GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
            max_tokens=GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
            timeout=15,
            drop_params=True,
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

    logger.debug(
        (
            f"Guardrail model probe succeeded for model={canonical_model} "
            f"in {int((time.perf_counter() - started) * 1000)}ms"
        ),
        event="guardrails.model_probe.succeeded",
        data={"model": canonical_model, "tenant": tenant},
    )
