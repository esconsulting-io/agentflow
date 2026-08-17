"""Verify tenant LLM credentials can reach specific provider model IDs."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from typing import Any

import httpx

from framework.llm.model_registry import get_model_provider
from framework.services.tenant_llm_service import (
    OPENROUTER_PROVIDER_ID,
    resolve_tenant_litellm_credentials,
)

_PROVIDER_LIST_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models",
    "xai": "https://api.x.ai/v1/models",
    "google": "https://generativelanguage.googleapis.com/v1beta/models",
    OPENROUTER_PROVIDER_ID: "https://openrouter.ai/api/v1/models",
}


@dataclass(frozen=True)
class ProviderModelAccess:
    """Whether a catalog model is reachable with the tenant's provider credentials."""

    accessible: bool | None
    reason: str | None = None


def _provider_name_for_model(model_id: str) -> str:
    return get_model_provider(model_id, default="unknown") or "unknown"


def _normalize_provider_model_ids(provider: str, payload: Any) -> set[str]:
    if not isinstance(payload, dict):
        return set()

    if provider == "google":
        models = payload.get("models")
        if not isinstance(models, list):
            return set()
        normalized: set[str] = set()
        for entry in models:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                bare = name.strip()
                normalized.add(bare)
                if bare.startswith("models/"):
                    normalized.add(bare.removeprefix("models/"))
        return normalized

    entries = payload.get("data")
    if not isinstance(entries, list):
        return set()

    normalized: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if isinstance(model_id, str) and model_id.strip():
            normalized.add(model_id.strip())
    return normalized


def _candidate_provider_model_ids(model_id: str) -> set[str]:
    if "/" not in model_id:
        return {model_id}

    provider = get_model_provider(model_id, default="")
    bare = model_id.split("/", 1)[1]
    candidates = {model_id, bare}

    if provider == OPENROUTER_PROVIDER_ID:
        candidates.add(model_id.removeprefix("openrouter/"))
    elif provider == "google":
        candidates.update({bare.split("/")[-1], f"models/{bare}", f"models/{bare.split('/')[-1]}"})
    else:
        candidates.add(bare.split("/")[-1])

    return {candidate for candidate in candidates if candidate}


def _model_is_listed(model_id: str, provider_model_ids: set[str]) -> bool:
    if not provider_model_ids:
        return False
    candidates = _candidate_provider_model_ids(model_id)
    if candidates & provider_model_ids:
        return True
    return any(
        provider_model.endswith(f"/{candidate}") or provider_model == candidate
        for candidate in candidates
        for provider_model in provider_model_ids
    )


_PROVIDER_ENV_KEYS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "xai": "XAI_API_KEY",
    OPENROUTER_PROVIDER_ID: "OPENROUTER_API_KEY",
}


def _provider_env_api_key(provider: str) -> str | None:
    env_name = _PROVIDER_ENV_KEYS.get(provider)
    if not env_name:
        return None
    value = os.getenv(env_name, "").strip()
    return value or None


async def _fetch_provider_model_ids(
    *,
    tenant_id: str,
    provider: str,
    timeout_s: float = 10.0,
) -> set[str] | None:
    list_url = _PROVIDER_LIST_URLS.get(provider)
    if list_url is None:
        return None

    probe_model = next(iter(_candidate_provider_model_ids(f"{provider}/probe")), provider)
    try:
        credentials = await resolve_tenant_litellm_credentials(tenant_id, probe_model)
    except (RuntimeError, ValueError):
        return None

    params = credentials.params
    headers: dict[str, str] = {"Accept": "application/json"}
    request_url = list_url

    api_key = params.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        api_key = _provider_env_api_key(provider)
    if not isinstance(api_key, str) or not api_key.strip():
        return None

    if provider == "google":
        headers["x-goog-api-key"] = api_key.strip()
    else:
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    if provider == OPENROUTER_PROVIDER_ID:
        referer = params.get("http_referer") or params.get("HTTP-Referer")
        title = params.get("x_title") or params.get("X-Title")
        if isinstance(referer, str) and referer.strip():
            headers["HTTP-Referer"] = referer.strip()
        if isinstance(title, str) and title.strip():
            headers["X-Title"] = title.strip()

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.get(request_url, headers=headers)
            if response.status_code != 200:
                return None
            return _normalize_provider_model_ids(provider, response.json())
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _provider_list_probe_result(result: set[str] | None | BaseException) -> set[str] | None:
    if isinstance(result, BaseException):
        return None
    return result


async def resolve_provider_model_access(
    *,
    tenant_id: str,
    model_ids: list[str],
) -> dict[str, ProviderModelAccess]:
    """Return provider access annotations for ``model_ids``.

    ``accessible`` is ``True`` when the provider model list includes the model,
    ``False`` when the list was fetched and the model is missing, and ``None``
    when access could not be verified (unsupported provider or missing key).
    """
    if not model_ids:
        return {}

    providers = {_provider_name_for_model(model_id) for model_id in model_ids}
    sorted_providers = sorted(providers)
    provider_lists = await asyncio.gather(
        *[_fetch_provider_model_ids(tenant_id=tenant_id, provider=provider) for provider in sorted_providers],
        return_exceptions=True,
    )
    listed_by_provider = dict(
        zip(
            sorted_providers,
            (_provider_list_probe_result(result) for result in provider_lists),
            strict=True,
        )
    )

    access: dict[str, ProviderModelAccess] = {}
    for model_id in model_ids:
        provider = _provider_name_for_model(model_id)
        provider_list = listed_by_provider.get(provider)
        if provider_list is None:
            access[model_id] = ProviderModelAccess(accessible=None)
            continue
        if _model_is_listed(model_id, provider_list):
            access[model_id] = ProviderModelAccess(accessible=True)
            continue
        bare = model_id.split("/", 1)[-1]
        access[model_id] = ProviderModelAccess(
            accessible=False,
            reason=f"Provider credentials for '{provider}' do not include '{bare}'",
        )
    return access


async def assert_model_provider_access(*, tenant_id: str, model_id: str) -> None:
    """Raise ``ValueError`` when provider credentials cannot reach ``model_id``."""
    access = await resolve_provider_model_access(tenant_id=tenant_id, model_ids=[model_id])
    result = access.get(model_id)
    if result is None or result.accessible is not False:
        return
    raise ValueError(result.reason or f"Model '{model_id}' is not accessible with configured provider credentials.")
