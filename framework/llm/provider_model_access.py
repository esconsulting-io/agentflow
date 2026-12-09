"""Verify tenant LLM credentials can reach specific provider model IDs."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextvars
from dataclasses import dataclass
import time
from typing import TYPE_CHECKING, Any, Literal, TypedDict

import httpx

from config import environment as envvars
from framework.llm.model_registry import get_model_category, get_model_provider
from framework.llm.provider_metadata_http import get_provider_metadata_client
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_llm_service import (
    OPENROUTER_PROVIDER_ID,
    ResolvedLiteLLMCredentials,
    TenantProviderConfigurationSnapshot,
    provider_entitlement_reason,
    resolve_tenant_litellm_credentials,
)

if TYPE_CHECKING:
    from framework.services.tenant_llm_service import TenantLLMService

_PROVIDER_LIST_URLS: dict[str, str] = {
    "cohere": "https://api.cohere.com/v1/models?endpoint=rerank&page_size=1000",
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models",
    "xai": "https://api.x.ai/v1/models",
    "google": "https://generativelanguage.googleapis.com/v1beta/models",
    OPENROUTER_PROVIDER_ID: "https://openrouter.ai/api/v1/models",
}
_OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"

# Provider entitlement changes should reach a warm process quickly without
# making every dropdown request fan out to provider APIs. Unknown results get a
# much shorter TTL so a transient auth/network failure cannot suppress probing.
_PROVIDER_MODEL_ACCESS_SUCCESS_TTL_SECONDS = 30.0
_PROVIDER_MODEL_ACCESS_FAILURE_TTL_SECONDS = 1.0
# Past the success TTL, a non-empty list confirmed for the same credential
# version is served while one background probe refreshes it. Five minutes
# matches the exact Bedrock inventory TTL, so every provider in the picker
# shares one staleness bound. Older lists, empty lists and unknown results are
# never served stale; those callers wait on a fresh probe.
_PROVIDER_MODEL_ACCESS_STALE_MAX_AGE_SECONDS = 300.0
_PROVIDER_MODEL_ACCESS_CACHE_MAX_ENTRIES = 512
# Cold provider probes run concurrently. Three seconds bounds the whole picker
# request while allowing ordinary TLS/model-list calls to establish access.
PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS = 3.0

ProviderCredentialMode = Literal["active", "platform", "byo"]
_CredentialScopeKey = tuple[str, str, str, ProviderCredentialMode]
_ProviderProbeKey = tuple[str, str, str, ProviderCredentialMode, bool]


class _DecisionModelsKwargs(TypedDict, total=False):
    """Optional ``decision_models`` kwarg, forwarded only when set so fetchers keep their default."""

    decision_models: bool


def _decision_models_kwargs(enabled: bool) -> _DecisionModelsKwargs:
    return {"decision_models": True} if enabled else {}


@dataclass(frozen=True)
class _ProviderModelAccessCacheEntry:
    provider_model_ids: frozenset[str] | None
    confirmed_at: float
    fresh_until: float
    servable_until: float


@dataclass(frozen=True)
class ProviderModelAccess:
    """Whether a catalog model is reachable with the tenant's provider credentials."""

    accessible: bool | None
    reason: str | None = None


class ProviderCredentialValidationError(ValueError):
    """Candidate provider credentials could not be verified without inference."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "provider_error",
        model_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.model_id = model_id


def _provider_name_for_model(model_id: str) -> str:
    return get_model_provider(model_id, default="unknown") or "unknown"


def is_provider_model_access_probe_supported(model_id: str) -> bool:
    """Return whether Core can verify this model through provider inventory."""
    provider = _provider_name_for_model(model_id)
    # Bedrock uses its credential- and region-scoped discovery service rather
    # than the generic HTTP model-list probes below.
    return provider == "bedrock" or provider in _PROVIDER_LIST_URLS


def _normalize_provider_model_ids(provider: str, payload: Any) -> set[str]:
    if not isinstance(payload, dict):
        return set()

    if provider == "cohere":
        models = payload.get("models")
        if not isinstance(models, list) or payload.get("next_page_token") is not None:
            raise ProviderCredentialValidationError("Cohere model discovery returned an incomplete response")
        if any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or not entry["name"]
            or entry["name"] != entry["name"].strip()
            for entry in models
        ):
            raise ProviderCredentialValidationError("Cohere model discovery returned invalid model names")
        return {entry["name"] for entry in models}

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
    return bool(_candidate_provider_model_ids(model_id) & provider_model_ids)


_PROVIDER_ENV_KEYS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "xai": "XAI_API_KEY",
    "cohere": "COHERE_API_KEY",
    OPENROUTER_PROVIDER_ID: "OPENROUTER_API_KEY",
}


def _provider_env_api_key(provider: str) -> str | None:
    env_name = _PROVIDER_ENV_KEYS.get(provider)
    if not env_name:
        return None
    value = envvars.read_env(env_name, "").strip()
    return value or None


def _provider_model_list_payload_is_authoritative(provider: str, payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    list_field = "models" if provider in {"google", "cohere"} else "data"
    return isinstance(payload.get(list_field), list)


async def _request_provider_model_ids(
    *,
    tenant_id: str,
    provider: str,
    credential_mode: ProviderCredentialMode = "active",
    credentials: ResolvedLiteLLMCredentials | None = None,
    timeout_s: float = 10.0,
    decision_models: bool = False,
) -> set[str]:
    list_url = _PROVIDER_LIST_URLS.get(provider)
    if list_url is None:
        raise ProviderCredentialValidationError(f"Provider {provider!r} does not expose model discovery")

    if credentials is None:
        try:
            credentials = await resolve_tenant_litellm_credentials(
                tenant_id,
                f"{provider}/probe",
                credential_mode=credential_mode,
            )
        except (RuntimeError, ValueError) as exc:
            raise ProviderCredentialValidationError("Provider credentials are unavailable") from exc

    params = credentials.params
    headers: dict[str, str] = {"Accept": "application/json"}
    request_url = list_url
    if decision_models:
        if provider != OPENROUTER_PROVIDER_ID:
            raise ProviderCredentialValidationError("Native decision discovery requires OpenRouter")
        request_url += "?endpoints=/api/alpha/decisions"

    api_key = params.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        api_key = _provider_env_api_key(provider)
    if not isinstance(api_key, str) or not api_key.strip():
        raise ProviderCredentialValidationError("Provider API key is unavailable")

    if provider == "google":
        headers["x-goog-api-key"] = api_key.strip()
    elif provider == "anthropic":
        headers["x-api-key"] = api_key.strip()
        headers["anthropic-version"] = "2023-06-01"
        headers.pop("Authorization", None)
    else:
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    if provider == OPENROUTER_PROVIDER_ID:
        extra_headers = params.get("extra_headers")
        referer = extra_headers.get("HTTP-Referer") if isinstance(extra_headers, dict) else None
        title = extra_headers.get("X-OpenRouter-Title") if isinstance(extra_headers, dict) else None
        if isinstance(referer, str) and referer.strip():
            headers["HTTP-Referer"] = referer.strip()
        if isinstance(title, str) and title.strip():
            headers["X-OpenRouter-Title"] = title.strip()

    try:
        client = get_provider_metadata_client(request_url)
        if provider == OPENROUTER_PROVIDER_ID:
            key_response = await client.get(_OPENROUTER_KEY_URL, headers=headers, timeout=timeout_s)
            if key_response.status_code != 200:
                raise ProviderCredentialValidationError(
                    f"Provider credential validation failed with HTTP {key_response.status_code}",
                    code=("credential_rejected" if key_response.status_code in {401, 403} else "provider_error"),
                )
        response = await client.get(request_url, headers=headers, timeout=timeout_s)
        if response.status_code != 200:
            raise ProviderCredentialValidationError(
                f"Provider credential validation failed with HTTP {response.status_code}",
                code=("credential_rejected" if response.status_code in {401, 403} else "provider_error"),
            )
        payload = response.json()
        if not _provider_model_list_payload_is_authoritative(provider, payload):
            raise ProviderCredentialValidationError("Provider model discovery returned an invalid response")
        return _normalize_provider_model_ids(provider, payload)
    except ProviderCredentialValidationError:
        raise
    except httpx.TimeoutException as exc:
        raise ProviderCredentialValidationError(
            "Provider credential validation timed out",
            code="provider_timeout",
        ) from exc
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ProviderCredentialValidationError("Provider credential validation failed") from exc


async def _fetch_provider_model_ids(
    *,
    tenant_id: str,
    provider: str,
    credential_mode: ProviderCredentialMode = "active",
    credentials: ResolvedLiteLLMCredentials | None = None,
    timeout_s: float = 10.0,
    decision_models: bool = False,
) -> set[str] | None:
    try:
        return await _request_provider_model_ids(
            tenant_id=tenant_id,
            provider=provider,
            credential_mode=credential_mode,
            credentials=credentials,
            timeout_s=timeout_s,
            **_decision_models_kwargs(decision_models),
        )
    except ProviderCredentialValidationError as exc:
        # Only the provider-wide credential validator establishes rejection;
        # transient failures and model-specific exclusions stay indeterminate.
        return set() if exc.code == "credential_rejected" else None


async def validate_candidate_provider_credentials(
    *,
    provider: str,
    api_key: str,
    model_ids: list[str],
) -> None:
    """Validate candidate credentials through provider-owned, non-billable APIs."""
    inventories = {get_model_category(model) == "decision" for model in model_ids} if model_ids else {False}
    lists = await asyncio.gather(
        *(
            _request_provider_model_ids(
                tenant_id="candidate",
                provider=provider,
                credentials=ResolvedLiteLLMCredentials(params={"api_key": api_key}),
                **_decision_models_kwargs(native),
            )
            for native in (False, True)
            if native in inventories
        )
    )
    listed_models = set().union(*lists)
    unavailable = next((model_id for model_id in model_ids if not _model_is_listed(model_id, listed_models)), None)
    if unavailable is not None:
        raise ProviderCredentialValidationError(
            f"Provider credentials for {provider!r} do not include {unavailable.split('/', 1)[-1]!r}",
            code="model_not_accessible",
            model_id=unavailable,
        )


def _read_provider_model_access_cache(key: _ProviderProbeKey, now: float) -> _ProviderModelAccessCacheEntry | None:
    """Return the entry for ``key`` while it is fresh or still servable stale."""
    entry = _access_caches.probes.get(key)
    if entry is None:
        return None
    if now >= entry.servable_until:
        del _access_caches.probes[key]
        return None
    _access_caches.probes.move_to_end(key)
    return entry


def _cache_entry_model_ids(entry: _ProviderModelAccessCacheEntry) -> set[str] | None:
    return None if entry.provider_model_ids is None else set(entry.provider_model_ids)


def _store_provider_model_access_cache(key: _ProviderProbeKey, provider_model_ids: set[str] | None) -> None:
    now = time.monotonic()
    if provider_model_ids is None:
        fresh_until = servable_until = now + _PROVIDER_MODEL_ACCESS_FAILURE_TTL_SECONDS
    else:
        fresh_until = now + _PROVIDER_MODEL_ACCESS_SUCCESS_TTL_SECONDS
        servable_until = now + _PROVIDER_MODEL_ACCESS_STALE_MAX_AGE_SECONDS if provider_model_ids else fresh_until
    _access_caches.probes[key] = _ProviderModelAccessCacheEntry(
        provider_model_ids=frozenset(provider_model_ids) if provider_model_ids is not None else None,
        confirmed_at=now,
        fresh_until=fresh_until,
        servable_until=servable_until,
    )
    _access_caches.probes.move_to_end(key)
    while len(_access_caches.probes) > _PROVIDER_MODEL_ACCESS_CACHE_MAX_ENTRIES:
        _access_caches.probes.popitem(last=False)


@dataclass(frozen=True)
class _TargetModelEvidence:
    available: bool
    observed_at: float
    expires_at: float


class _ModelAccessCaches:
    """Provider list probes (bounded LRU), their in-flight tasks, and per-target access evidence (bounded LRU)."""

    __slots__ = ("inflight", "probes", "targets")

    def __init__(self) -> None:
        self.probes: OrderedDict[_ProviderProbeKey, _ProviderModelAccessCacheEntry] = OrderedDict()
        self.inflight: dict[_ProviderProbeKey, asyncio.Task[set[str] | None]] = {}
        self.targets: OrderedDict[tuple[_CredentialScopeKey, str], _TargetModelEvidence] = OrderedDict()


_access_caches = _ModelAccessCaches()


def remember_target_model_access(
    *,
    tenant_id: str,
    provider: str,
    credential_version_id: str,
    credential_mode: ProviderCredentialMode,
    checked_model_ids: set[str],
    available_model_ids: set[str],
    observed_at: float,
    expires_at: float,
) -> None:
    """Publish evidence only for checked targets, preserving its original age.

    This is discovery visibility, not proof of InvokeModel permission. Unchecked
    models remain unknown. Credential versions include billing owner and region.
    """
    if not available_model_ids <= checked_model_ids:
        raise ValueError("Available model IDs must be a subset of checked model IDs")
    if not credential_version_id.strip():
        return
    scope = (tenant_id, provider, credential_version_id, credential_mode)
    for model_id in checked_model_ids:
        key = (scope, model_id)
        previous = _access_caches.targets.get(key)
        if previous is not None and previous.observed_at > observed_at:
            continue
        _access_caches.targets[key] = _TargetModelEvidence(
            available=model_id in available_model_ids, observed_at=observed_at, expires_at=expires_at
        )
        _access_caches.targets.move_to_end(key)
    while len(_access_caches.targets) > _PROVIDER_MODEL_ACCESS_CACHE_MAX_ENTRIES:
        _access_caches.targets.popitem(last=False)


async def _cached_target_model_access(
    tenant_id: str,
    provider: str,
    model_ids: list[str],
    credential_mode: ProviderCredentialMode,
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> dict[str, ProviderModelAccess]:
    result = {model_id: ProviderModelAccess(accessible=None) for model_id in model_ids}
    if not any(key[0][0] == tenant_id and key[0][1] == provider for key in _access_caches.targets):
        return result
    try:
        credentials = await resolve_tenant_litellm_credentials(
            tenant_id,
            f"{provider}/probe",
            credential_mode=credential_mode,
            provider_snapshot=provider_snapshot,
        )
    except (RuntimeError, ValueError):
        return result
    credential_version_id = credentials.credential_version_id
    if not isinstance(credential_version_id, str) or not credential_version_id.strip():
        return result
    scope = (tenant_id, provider, credential_version_id, credential_mode)
    for model_id in model_ids:
        key = (scope, model_id)
        evidence = _access_caches.targets.get(key)
        if evidence is None:
            continue
        if time.monotonic() >= evidence.expires_at:
            del _access_caches.targets[key]
            continue
        _access_caches.targets.move_to_end(key)
        if not evidence.available:
            get_logger().warning(
                f"Cached targeted discovery excludes {model_id}",
                event="model_access.target_excluded",
                data={
                    "tenant_id": tenant_id,
                    "model": model_id,
                    "credential_version_id": credentials.credential_version_id,
                    "credential_mode": credential_mode,
                    "evidence_source": "targeted_provider_discovery",
                    "evidence_age_seconds": time.monotonic() - evidence.observed_at,
                },
            )
        result[model_id] = ProviderModelAccess(
            accessible=evidence.available,
            reason=None if evidence.available else provider_entitlement_reason(model_id),
        )
    return result


async def _fetch_and_cache_provider_model_ids(
    *,
    key: _ProviderProbeKey,
    tenant_id: str,
    provider: str,
    credentials: ResolvedLiteLLMCredentials,
    refreshes_confirmed_at: float | None,
) -> set[str] | None:
    try:
        provider_model_ids = await _fetch_provider_model_ids(
            tenant_id=tenant_id,
            provider=provider,
            credentials=credentials,
            **_decision_models_kwargs(key[4]),
        )
    except Exception as exc:  # noqa: BLE001 - provider probing must remain advisory
        get_logger().warning(
            f"{provider} model list probe raised {type(exc).__name__}",
            event="model_access.provider_list_probe_error",
            data={
                "tenant_id": tenant_id,
                "provider": provider,
                "error_type": type(exc).__name__,
                "error": redact_text(str(exc)),
            },
        )
        provider_model_ids = None
    if provider_model_ids is None and refreshes_confirmed_at is not None:
        get_logger().warning(
            f"{provider} model list refresh failed; the stale list is no longer served",
            event="model_access.provider_list_refresh_failed",
            data={
                "tenant_id": tenant_id,
                "provider": provider,
                "credential_version_id": key[2],
                "credential_mode": key[3],
                "stale_age_seconds": time.monotonic() - refreshes_confirmed_at,
            },
        )
    _store_provider_model_access_cache(key, provider_model_ids)
    return provider_model_ids


def _provider_model_access_probe_completed(
    key: _ProviderProbeKey,
    task: asyncio.Task[set[str] | None],
) -> None:
    if _access_caches.inflight.get(key) is task:
        del _access_caches.inflight[key]
    if task.cancelled():
        return
    task.exception()


def _start_provider_model_access_probe(
    *,
    key: _ProviderProbeKey,
    tenant_id: str,
    provider: str,
    credentials: ResolvedLiteLLMCredentials,
    stale_entry: _ProviderModelAccessCacheEntry | None,
) -> asyncio.Task[set[str] | None]:
    """Start the single in-flight probe for ``key``; the in-flight map owns the task reference.

    A background refresh of a stale list runs in an empty context: it needs no
    database session or request state, and it outlives the request that started it.
    """
    probe = _fetch_and_cache_provider_model_ids(
        key=key,
        tenant_id=tenant_id,
        provider=provider,
        credentials=credentials,
        refreshes_confirmed_at=stale_entry.confirmed_at if stale_entry is not None else None,
    )
    task = (
        asyncio.create_task(probe, context=contextvars.Context())
        if stale_entry is not None
        else asyncio.create_task(probe)
    )
    _access_caches.inflight[key] = task
    task.add_done_callback(
        lambda completed, probe_key=key: _provider_model_access_probe_completed(probe_key, completed)
    )
    return task


async def _cached_provider_model_ids(
    *,
    tenant_id: str,
    provider: str,
    credential_mode: ProviderCredentialMode,
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    decision_models: bool = False,
) -> set[str] | None:
    if provider not in _PROVIDER_LIST_URLS:
        return None

    try:
        credentials = await resolve_tenant_litellm_credentials(
            tenant_id,
            f"{provider}/probe",
            credential_mode=credential_mode,
            provider_snapshot=provider_snapshot,
        )
    except (RuntimeError, ValueError):
        return None

    credential_version_id = credentials.credential_version_id
    if not isinstance(credential_version_id, str) or not credential_version_id.strip():
        return None

    key = (tenant_id, provider, credential_version_id.strip(), credential_mode, decision_models)
    now = time.monotonic()
    entry = _read_provider_model_access_cache(key, now)
    if entry is not None:
        if now >= entry.fresh_until and key not in _access_caches.inflight:
            _start_provider_model_access_probe(
                key=key,
                tenant_id=tenant_id,
                provider=provider,
                credentials=credentials,
                stale_entry=entry,
            )
        return _cache_entry_model_ids(entry)

    task = _access_caches.inflight.get(key)
    if task is None:
        task = _start_provider_model_access_probe(
            key=key,
            tenant_id=tenant_id,
            provider=provider,
            credentials=credentials,
            stale_entry=None,
        )

    return await asyncio.shield(task)


def _provider_list_probe_result(result: set[str] | None | BaseException) -> set[str] | None:
    if isinstance(result, BaseException):
        return None
    return result


async def _cached_only_provider_model_ids(
    *,
    tenant_id: str,
    provider: str,
    credential_mode: ProviderCredentialMode,
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    decision_models: bool = False,
) -> set[str] | None:
    """Read one provider's model list from cache without ever probing.

    The dispatch path cannot afford a provider round trip, and an unknown
    answer costs nothing there: the gate fails open, so a cold cache simply
    leaves dispatch exactly as it was before the probe existed. Only a fresh
    list counts here; a list past its success TTL reads as unknown.
    """
    # Resolving credentials just to build the cache key would itself be a
    # database read on a cold credential cache -- a cost paid on the dispatch
    # path for a lookup that is about to miss anyway. Nothing fresh has been
    # probed for this tenant and provider unless a fresh entry already exists,
    # so check that first: it is a bounded in-memory scan and it short-circuits
    # the common case to zero I/O.
    scan_now = time.monotonic()
    if not any(
        key[0] == tenant_id and key[1] == provider and key[4] == decision_models and scan_now < entry.fresh_until
        for key, entry in _access_caches.probes.items()
    ):
        return None
    try:
        credentials = await resolve_tenant_litellm_credentials(
            tenant_id,
            f"{provider}/probe",
            credential_mode=credential_mode,
            provider_snapshot=provider_snapshot,
        )
    except (RuntimeError, ValueError):
        return None
    credential_version_id = credentials.credential_version_id
    if not isinstance(credential_version_id, str) or not credential_version_id.strip():
        return None
    now = time.monotonic()
    entry = _read_provider_model_access_cache(
        (tenant_id, provider, credential_version_id.strip(), credential_mode, decision_models), now
    )
    if entry is None or now >= entry.fresh_until:
        return None
    return _cache_entry_model_ids(entry)


async def resolve_provider_model_access(
    *,
    tenant_id: str,
    model_ids: list[str],
    credential_mode: ProviderCredentialMode = "active",
    cached_only: bool = False,
    deadline_s: float | None = None,
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> dict[str, ProviderModelAccess]:
    """Return provider access annotations for ``model_ids``.

    ``accessible`` is ``True`` when the provider model list includes the model,
    ``False`` when the list was fetched and the model is missing, and ``None``
    when access could not be verified (unsupported provider or missing key).

    ``cached_only`` never issues a provider request, so the caller pays no
    network latency and simply gets ``None`` for anything not already probed.
    ``deadline_s`` bounds how long a probing caller waits for the provider
    probes collectively, while preserving results from providers that finish
    before the deadline. Each unfinished in-flight fetch is shielded, so a
    caller that gives up still warms the cache for the next one. A timed-out
    provider degrades to ``None`` -- unknown -- and never to ``False``. A
    non-empty list confirmed for the same credential version within
    ``_PROVIDER_MODEL_ACCESS_STALE_MAX_AGE_SECONDS`` answers immediately while
    one background probe refreshes it.
    """
    if not model_ids:
        return {}

    providers = {
        (_provider_name_for_model(model_id), get_model_category(model_id) == "decision") for model_id in model_ids
    }
    sorted_providers = sorted(providers)
    probe = _cached_only_provider_model_ids if cached_only else _cached_provider_model_ids
    probe_tasks = {
        (provider, native): asyncio.create_task(
            _cached_target_model_access(
                tenant_id,
                provider,
                [model_id for model_id in model_ids if _provider_name_for_model(model_id) == provider],
                credential_mode,
                provider_snapshot,
            )
            if provider == "bedrock"
            else probe(
                tenant_id=tenant_id,
                provider=provider,
                credential_mode=credential_mode,
                provider_snapshot=provider_snapshot,
                **_decision_models_kwargs(native),
            )
        )
        for provider, native in sorted_providers
    }
    try:
        completed, pending = await asyncio.wait(probe_tasks.values(), timeout=deadline_s)
    except asyncio.CancelledError:
        for task in probe_tasks.values():
            task.cancel()
        await asyncio.gather(*probe_tasks.values(), return_exceptions=True)
        raise
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    targeted_access: dict[str, ProviderModelAccess] = {}
    listed_by_provider: dict[tuple[str, bool], set[str] | None] = {}
    for provider, task in probe_tasks.items():
        if task not in completed or task.cancelled():
            listed_by_provider[provider] = None
            continue
        exception = task.exception()
        result = exception if exception is not None else task.result()
        if isinstance(result, dict):
            targeted_access.update(result)
        else:
            listed_by_provider[provider] = _provider_list_probe_result(result)

    access: dict[str, ProviderModelAccess] = dict(targeted_access)
    for model_id in model_ids:
        if model_id in targeted_access:
            continue
        provider = _provider_name_for_model(model_id)
        provider_list = listed_by_provider.get((provider, get_model_category(model_id) == "decision"))
        if provider_list is None:
            access[model_id] = ProviderModelAccess(accessible=None)
            continue
        if _model_is_listed(model_id, provider_list):
            access[model_id] = ProviderModelAccess(accessible=True)
            continue
        access[model_id] = ProviderModelAccess(
            accessible=False,
            reason=provider_entitlement_reason(model_id),
        )
    return access


async def assert_model_provider_access(*, tenant_id: str, model_id: str) -> None:
    """Raise ``ValueError`` when provider credentials cannot reach ``model_id``."""
    access = await resolve_provider_model_access(tenant_id=tenant_id, model_ids=[model_id])
    result = access.get(model_id)
    if result is None or result.accessible is not False:
        return
    raise ValueError(result.reason or f"Model '{model_id}' is not accessible with configured provider credentials.")


async def resolve_scope_provider_access(
    service: TenantLLMService,
    *,
    tenant_id: str,
    model_ids: list[str],
    credential_mode: Literal["platform", "byo"],
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> dict[str, ProviderModelAccess]:
    """Resolve credential-scoped inventory, including exact Bedrock inference targets.

    Provider model-list probes and Bedrock target discovery are independent
    network reads under the same picker deadline, so they run concurrently and
    a cold request waits for the slower of the two rather than their sum.
    """
    from framework.llm.providers.bedrock_access import BedrockModelDiscoveryError
    from framework.services.tenant_llm_service import BEDROCK_PROVIDER_ID

    provider_access = resolve_provider_model_access(
        tenant_id=tenant_id,
        model_ids=model_ids,
        credential_mode=credential_mode,
        provider_snapshot=provider_snapshot,
        deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
    )
    bedrock_model_ids = [
        model_id for model_id in model_ids if get_model_provider(model_id, default="") == BEDROCK_PROVIDER_ID
    ]
    if not bedrock_model_ids:
        return await provider_access

    async def bedrock_accessible_ids() -> frozenset[str] | None:
        """Return the exact accessible Bedrock targets, or ``None`` when discovery cannot verify them."""
        try:
            return await service.get_bedrock_accessible_model_ids(
                tenant_id,
                model_ids=bedrock_model_ids,
                credential_mode=credential_mode,
                provider_snapshot=provider_snapshot,
                deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
            )
        except (BedrockModelDiscoveryError, RuntimeError, ValueError) as exc:
            get_logger().warning(
                "Bedrock access could not be verified for this credential scope",
                event="model_access.bedrock_unverified",
                data={"tenant_id": tenant_id, "credential_mode": credential_mode, "error": str(exc)},
            )
            return None

    access, accessible_ids = await asyncio.gather(provider_access, bedrock_accessible_ids())
    if accessible_ids is None:
        access.update(
            {
                model_id: ProviderModelAccess(
                    accessible=None,
                    reason="Bedrock access could not be verified for this exact inference target.",
                )
                for model_id in bedrock_model_ids
            }
        )
        return access
    access.update(
        {
            model_id: ProviderModelAccess(
                accessible=model_id in accessible_ids,
                reason=(
                    None
                    if model_id in accessible_ids
                    else "Bedrock did not list this exact inference target for the resolved credentials and region."
                ),
            )
            for model_id in bedrock_model_ids
        }
    )
    return access
