"""Amazon Bedrock credential validation and model discovery helpers."""

import asyncio
from collections import OrderedDict
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import time
from typing import Any, Literal, cast

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
import httpx

from framework.llm.model_registry import (
    get_model_category,
    get_model_provider,
    get_model_spec,
    sort_model_ids_for_display,
)
from framework.security.fingerprints import credential_fingerprint

_BEDROCK_MODEL_DISCOVERY_CACHE_TTL = 300
_BEDROCK_MODEL_DISCOVERY_CACHE_MAX = 500
BEDROCK_MODEL_DISCOVERY_DEADLINE_SECONDS = 5.0
_BEDROCK_FOUNDATION_ACCESS_CONCURRENCY = 8
_BEDROCK_FOUNDATION_ACCESS_TARGET_MAX = 256
# GetFoundationModelAvailability errors that definitively answer "this exact
# model is not available to these credentials in this region": denied access,
# a model ID the region does not know (404), or a model ID the API rejects
# (``modelId`` is the operation's only input). Throttling, 5xx and every other
# error stay failures so a transient outage is never cached as unavailability.
_BEDROCK_TARGET_UNAVAILABLE_ERROR_CODES = frozenset(
    {"AccessDeniedException", "UnauthorizedException", "ResourceNotFoundException", "ValidationException"}
)

BEDROCK_PROVIDER_ID = "bedrock"
BEDROCK_AUTH_MODE_API_KEY = "api_key"
BEDROCK_AUTH_MODE_AWS_CREDENTIALS = "aws_credentials"
BEDROCK_AUTH_MODES = frozenset({BEDROCK_AUTH_MODE_API_KEY, BEDROCK_AUTH_MODE_AWS_CREDENTIALS})
BEDROCK_AUTH_MODE_KEY = "bedrock_auth_mode"
BEDROCK_REGION_KEY = "bedrock_region"
BEDROCK_DISCOVERED_MODEL_IDS_KEY = "bedrock_discovered_model_ids"


@dataclass(frozen=True)
class BedrockCredentialPayload:
    auth_mode: Literal["api_key", "aws_credentials"]
    aws_region: str
    api_key: str | None = None
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None


@dataclass(frozen=True)
class BedrockDiscoveredModel:
    id: str


class BedrockModelDiscoveryError(ValueError):
    """A configured Bedrock provider failed while its exact inventory was read."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_bedrock_auth_mode(
    auth_mode: str | None,
    *,
    default_api_key: bool = False,
) -> Literal["api_key", "aws_credentials"]:
    if auth_mode is None and default_api_key:
        return BEDROCK_AUTH_MODE_API_KEY
    if not isinstance(auth_mode, str) or not auth_mode:
        raise ValueError("Bedrock auth_mode is required.")
    if auth_mode != auth_mode.strip():
        raise ValueError("Bedrock auth_mode cannot include leading or trailing whitespace.")
    if auth_mode not in BEDROCK_AUTH_MODES:
        raise ValueError(
            f"Unsupported Bedrock auth_mode: {auth_mode!r}. Supported values: {sorted(BEDROCK_AUTH_MODES)}"
        )
    return cast(Literal["api_key", "aws_credentials"], auth_mode)


def validate_bedrock_region(region: str | None) -> str:
    if not isinstance(region, str) or not region:
        raise ValueError("Bedrock configurations require aws_region.")
    if region != region.strip():
        raise ValueError("Bedrock aws_region cannot include leading or trailing whitespace.")
    return region


def validate_bedrock_secret_value(value: str | None, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Bedrock {field_name} is required.")
    if value != value.strip():
        raise ValueError(f"Bedrock {field_name} cannot include leading or trailing whitespace.")
    return value


def bedrock_litellm_params(payload: BedrockCredentialPayload) -> dict[str, str]:
    if not payload.aws_region or payload.aws_region != payload.aws_region.strip():
        raise ValueError("Bedrock aws_region is required and cannot include leading or trailing whitespace.")
    params = {"aws_region_name": payload.aws_region}
    if payload.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
        if not payload.api_key or payload.api_key != payload.api_key.strip():
            raise ValueError("Bedrock API key auth requires api_key without leading or trailing whitespace.")
        params["api_key"] = payload.api_key
        return params
    if payload.auth_mode != BEDROCK_AUTH_MODE_AWS_CREDENTIALS:
        raise ValueError(f"Unsupported Bedrock auth_mode: {payload.auth_mode!r}.")
    if not payload.aws_access_key_id or payload.aws_access_key_id != payload.aws_access_key_id.strip():
        raise ValueError(
            "Bedrock AWS credential auth requires aws_access_key_id without leading or trailing whitespace."
        )
    if not payload.aws_secret_access_key or payload.aws_secret_access_key != payload.aws_secret_access_key.strip():
        raise ValueError(
            "Bedrock AWS credential auth requires aws_secret_access_key without leading or trailing whitespace."
        )
    if payload.aws_session_token is not None and payload.aws_session_token != payload.aws_session_token.strip():
        raise ValueError("Bedrock aws_session_token cannot include leading or trailing whitespace.")
    params["aws_access_key_id"] = payload.aws_access_key_id
    params["aws_secret_access_key"] = payload.aws_secret_access_key
    if payload.aws_session_token:
        params["aws_session_token"] = payload.aws_session_token
    return params


def bedrock_model_id_from_provider_id(model_id: str) -> str:
    if not model_id:
        raise ValueError("Bedrock model id cannot be empty.")
    if model_id != model_id.strip():
        raise ValueError("Bedrock model id cannot include leading or trailing whitespace.")
    return model_id if model_id.startswith(f"{BEDROCK_PROVIDER_ID}/") else f"{BEDROCK_PROVIDER_ID}/{model_id}"


def bedrock_model_id_set_from_preferences(model_preferences: Any, key: str, label: str) -> frozenset[str]:
    if model_preferences is None:
        return frozenset()
    if not isinstance(model_preferences, dict):
        raise ValueError("Bedrock model_preferences must be an object.")
    if key not in model_preferences:
        return frozenset()
    raw_ids = model_preferences.get(key)
    if not isinstance(raw_ids, list):
        raise ValueError(f"Bedrock {label} must be a list.")
    model_ids: set[str] = set()
    for raw_model_id in raw_ids:
        if not isinstance(raw_model_id, str):
            raise ValueError(f"Bedrock {label} must be strings.")
        if not raw_model_id:
            raise ValueError(f"Bedrock {label[:-1]} cannot be empty.")
        if raw_model_id != raw_model_id.strip():
            raise ValueError(f"Bedrock {label[:-1]} cannot include leading or trailing whitespace.")
        model_ids.add(raw_model_id)
    return frozenset(model_ids)


def bedrock_discovered_model_ids_from_preferences(model_preferences: Any) -> frozenset[str]:
    return bedrock_model_id_set_from_preferences(
        model_preferences,
        BEDROCK_DISCOVERED_MODEL_IDS_KEY,
        "discovered model ids",
    )


def bedrock_model_preferences(
    model_preferences: dict | None,
    *,
    auth_mode: Literal["api_key", "aws_credentials"],
    aws_region: str,
    discovered_models: list[BedrockDiscoveredModel] | None = None,
) -> dict:
    if model_preferences is not None and not isinstance(model_preferences, dict):
        raise ValueError("Bedrock model_preferences must be an object.")
    preferences = dict(model_preferences) if model_preferences is not None else {}
    preferences.pop("bedrock_discovered_vision_model_ids", None)
    preferences[BEDROCK_AUTH_MODE_KEY] = auth_mode
    preferences[BEDROCK_REGION_KEY] = aws_region
    if discovered_models is not None:
        preferences[BEDROCK_DISCOVERED_MODEL_IDS_KEY] = sorted(model.id for model in discovered_models)
    return preferences


def bedrock_auth_mode_from_preferences(model_preferences: Any) -> Literal["api_key", "aws_credentials"]:
    if not isinstance(model_preferences, dict):
        raise ValueError("Stored Bedrock configuration is missing model_preferences.")
    auth_mode = model_preferences.get(BEDROCK_AUTH_MODE_KEY)
    if not isinstance(auth_mode, str) or not auth_mode:
        raise ValueError("Stored Bedrock configuration is missing bedrock_auth_mode.")
    return validate_bedrock_auth_mode(auth_mode)


def bedrock_region_from_preferences(model_preferences: Any) -> str:
    if not isinstance(model_preferences, dict):
        raise ValueError("Stored Bedrock configuration is missing model_preferences.")
    return validate_bedrock_region(cast(str | None, model_preferences.get(BEDROCK_REGION_KEY)))


def encode_bedrock_payload(payload: BedrockCredentialPayload) -> str:
    data: dict[str, str] = {
        "auth_mode": payload.auth_mode,
        "aws_region": payload.aws_region,
    }
    if payload.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
        if not payload.api_key:
            raise ValueError("Bedrock API key auth requires api_key.")
        data["api_key"] = payload.api_key
    else:
        if not payload.aws_access_key_id or not payload.aws_secret_access_key:
            raise ValueError("Bedrock AWS credential auth requires aws_access_key_id and aws_secret_access_key.")
        data["aws_access_key_id"] = payload.aws_access_key_id
        data["aws_secret_access_key"] = payload.aws_secret_access_key
        if payload.aws_session_token:
            data["aws_session_token"] = payload.aws_session_token
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def decode_bedrock_payload(value: str) -> BedrockCredentialPayload:
    try:
        raw = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("Stored Bedrock credentials must be a JSON object.") from exc
    if not isinstance(raw, dict):
        raise ValueError("Stored Bedrock credentials must be an object.")

    auth_mode = validate_bedrock_auth_mode(cast(str | None, raw.get("auth_mode")))
    region = validate_bedrock_region(cast(str | None, raw.get("aws_region")))
    if auth_mode == BEDROCK_AUTH_MODE_API_KEY:
        api_key = validate_bedrock_secret_value(cast(str | None, raw.get("api_key")), "api_key")
        return BedrockCredentialPayload(auth_mode=auth_mode, aws_region=region, api_key=api_key)

    access_key_id = validate_bedrock_secret_value(cast(str | None, raw.get("aws_access_key_id")), "aws_access_key_id")
    secret_access_key = validate_bedrock_secret_value(
        cast(str | None, raw.get("aws_secret_access_key")),
        "aws_secret_access_key",
    )
    session_token = raw.get("aws_session_token")
    if session_token is not None and not isinstance(session_token, str):
        raise ValueError("Stored Bedrock AWS credential payload has invalid aws_session_token.")
    if isinstance(session_token, str) and session_token != session_token.strip():
        raise ValueError("Stored Bedrock AWS credential payload aws_session_token cannot include whitespace.")
    return BedrockCredentialPayload(
        auth_mode=auth_mode,
        aws_region=region,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        aws_session_token=session_token or None,
    )


def bedrock_secret_metadata(payload: BedrockCredentialPayload) -> tuple[str, str]:
    if payload.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
        secret = validate_bedrock_secret_value(payload.api_key, "api_key")
    else:
        secret = validate_bedrock_secret_value(payload.aws_access_key_id, "aws_access_key_id")
    return secret[-4:] if len(secret) >= 4 else secret, credential_fingerprint(secret)


def bedrock_discovered_model_id_set(models: list[BedrockDiscoveredModel]) -> set[str]:
    return {model.id for model in models}


def sort_bedrock_discovered_models(models: list[BedrockDiscoveredModel]) -> list[BedrockDiscoveredModel]:
    by_id = {model.id: model for model in models}
    return [by_id[model_id] for model_id in sort_model_ids_for_display(by_id)]


def _is_supported_bedrock_model(model_id: str) -> bool:
    spec = get_model_spec(model_id)
    return get_model_provider(model_id, default="") == BEDROCK_PROVIDER_ID and (
        get_model_category(model_id) == "embedding" or spec is not None
    )


@dataclass(frozen=True)
class BedrockDiscoveryEvidence:
    models: tuple[BedrockDiscoveredModel, ...]
    observed_at: float
    expires_at: float


class BedrockModelDiscovery:
    def __init__(self) -> None:
        self._cache: OrderedDict[str, BedrockDiscoveryEvidence] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[BedrockDiscoveryEvidence]] = {}

    def invalidate_tenant(self, tenant_id: str) -> None:
        stale_keys = [cache_key for cache_key in self._cache if cache_key.startswith(f"{tenant_id}:")]
        for cache_key in stale_keys:
            del self._cache[cache_key]

    async def discover_cached(
        self,
        tenant_id: str,
        credentials: BedrockCredentialPayload,
        *,
        refresh: bool = False,
        target_model_ids: Collection[str] | None = None,
    ) -> list[BedrockDiscoveredModel]:
        evidence = await self.discover_evidence(
            tenant_id, credentials, refresh=refresh, target_model_ids=target_model_ids
        )
        return list(evidence.models)

    async def discover_evidence(
        self,
        tenant_id: str,
        credentials: BedrockCredentialPayload,
        *,
        refresh: bool = False,
        target_model_ids: Collection[str] | None = None,
    ) -> BedrockDiscoveryEvidence:
        cache_key = self._cache_key(tenant_id, credentials, target_model_ids=target_model_ids)
        cached = self._cache.get(cache_key)
        if cached is not None and not refresh:
            if time.monotonic() < cached.expires_at:
                self._cache.move_to_end(cache_key)
                return cached
            del self._cache[cache_key]
        task = self._inflight.get(cache_key)
        if task is None:
            task = asyncio.create_task(
                self._discover_and_cache(cache_key, credentials, target_model_ids, refresh=refresh)
            )
            self._inflight[cache_key] = task
            task.add_done_callback(lambda completed: self._discovery_completed(cache_key, completed))
        return await asyncio.shield(task)

    def _discovery_completed(self, key: str, task: asyncio.Task[BedrockDiscoveryEvidence]) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        if not task.cancelled():
            task.exception()

    async def _discover_and_cache(
        self,
        key: str,
        credentials: BedrockCredentialPayload,
        target_model_ids: Collection[str] | None,
        *,
        refresh: bool,
    ) -> BedrockDiscoveryEvidence:
        observed_at = time.monotonic()
        if (
            credentials.auth_mode == BEDROCK_AUTH_MODE_AWS_CREDENTIALS
            and target_model_ids
            and all(self._is_profile_target(model_id) for model_id in target_model_ids)
        ):
            # Main and helper selectors ask for different exact targets, but
            # ListInferenceProfiles reads the same credential-scoped inventory.
            inventory = await self._profile_evidence(key.rsplit(":", 1)[0], credentials, refresh=refresh)
            targets = set(target_model_ids)
            evidence = BedrockDiscoveryEvidence(
                tuple(model for model in inventory.models if model.id in targets),
                inventory.observed_at,
                inventory.expires_at,
            )
        else:
            models = await self.discover_from_payload(credentials, target_model_ids=target_model_ids)
            evidence = BedrockDiscoveryEvidence(
                tuple(models), observed_at, observed_at + _BEDROCK_MODEL_DISCOVERY_CACHE_TTL
            )
        if len(self._cache) >= _BEDROCK_MODEL_DISCOVERY_CACHE_MAX:
            self._cache.popitem(last=False)
        self._cache[key] = evidence
        return evidence

    async def _profile_evidence(
        self, scope_key: str, credentials: BedrockCredentialPayload, *, refresh: bool
    ) -> BedrockDiscoveryEvidence:
        key = f"{scope_key}:profiles"
        cached = self._cache.get(key)
        if cached is not None and not refresh and time.monotonic() < cached.expires_at:
            self._cache.move_to_end(key)
            return cached
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._read_profiles(key, credentials))
            self._inflight[key] = task
            task.add_done_callback(lambda completed: self._discovery_completed(key, completed))
        return await asyncio.shield(task)

    async def _read_profiles(self, key: str, credentials: BedrockCredentialPayload) -> BedrockDiscoveryEvidence:
        observed_at = time.monotonic()

        def read() -> list[BedrockDiscoveredModel]:
            try:
                client = boto3.client(
                    "bedrock",
                    region_name=credentials.aws_region,
                    aws_access_key_id=credentials.aws_access_key_id,
                    aws_secret_access_key=credentials.aws_secret_access_key,
                    aws_session_token=credentials.aws_session_token,
                )
            except NoCredentialsError as exc:
                raise BedrockModelDiscoveryError(
                    "Bedrock AWS credentials are unavailable for model discovery."
                ) from exc
            except (BotoCoreError, ClientError) as exc:
                raise BedrockModelDiscoveryError("Bedrock model discovery failed for AWS credentials.") from exc
            try:
                return sort_bedrock_discovered_models(self._discover_bedrock_inference_profiles_sync(client))
            finally:
                client.close()

        models = await asyncio.to_thread(read)
        evidence = BedrockDiscoveryEvidence(
            tuple(models), observed_at, observed_at + _BEDROCK_MODEL_DISCOVERY_CACHE_TTL
        )
        if len(self._cache) >= _BEDROCK_MODEL_DISCOVERY_CACHE_MAX:
            self._cache.popitem(last=False)
        self._cache[key] = evidence
        return evidence

    @staticmethod
    def _is_profile_target(model_id: str) -> bool:
        raw = model_id.removeprefix(f"{BEDROCK_PROVIDER_ID}/")
        return raw.startswith("arn:") or raw.partition(".")[0] in {"apac", "au", "eu", "global", "jp", "us"}

    async def discover_from_payload(
        self,
        credentials: BedrockCredentialPayload,
        *,
        target_model_ids: Collection[str] | None = None,
    ) -> list[BedrockDiscoveredModel]:
        if credentials.auth_mode == BEDROCK_AUTH_MODE_API_KEY:
            discovered = await self._discover_bedrock_api_key_models(credentials)
            if target_model_ids is None:
                return discovered
            targets = set(target_model_ids)
            return [model for model in discovered if model.id in targets]
        if target_model_ids is not None:
            return await asyncio.to_thread(
                self._discover_bedrock_model_targets_sync,
                credentials,
                target_model_ids,
            )
        return await asyncio.to_thread(self._discover_bedrock_foundation_models_sync, credentials)

    @staticmethod
    def _cache_key(
        tenant_id: str,
        credentials: BedrockCredentialPayload,
        *,
        target_model_ids: Collection[str] | None = None,
    ) -> str:
        material = (
            credentials.api_key,
            credentials.aws_access_key_id,
            credentials.aws_secret_access_key,
            credentials.aws_session_token,
        )
        fingerprint = credential_fingerprint(json.dumps(material)) if any(material) else "platform"
        target_marker = "inventory"
        if target_model_ids is not None:
            canonical_targets = "\0".join(sorted(set(target_model_ids)))
            target_marker = hashlib.sha256(canonical_targets.encode()).hexdigest()
        return f"{tenant_id}:{credentials.auth_mode}:{credentials.aws_region}:{fingerprint}:{target_marker}"

    @staticmethod
    def _bedrock_string_set(value: Any, field_name: str, model_id: str) -> frozenset[str]:
        if value is None:
            return frozenset()
        if not isinstance(value, list):
            raise ValueError(f"Bedrock model {model_id!r} {field_name} must be a list.")
        values: set[str] = set()
        for raw_value in value:
            if not isinstance(raw_value, str):
                raise ValueError(f"Bedrock model {model_id!r} {field_name} entries must be strings.")
            if not raw_value:
                raise ValueError(f"Bedrock model {model_id!r} {field_name} entries cannot be empty.")
            if raw_value != raw_value.strip():
                raise ValueError(
                    f"Bedrock model {model_id!r} {field_name} entries cannot include leading or trailing whitespace."
                )
            values.add(raw_value)
        return frozenset(values)

    async def _discover_bedrock_api_key_models(
        self,
        credentials: BedrockCredentialPayload,
    ) -> list[BedrockDiscoveredModel]:
        if not credentials.api_key:
            raise ValueError("Bedrock API key auth requires api_key for model discovery.")
        # Bedrock API keys use AWS's OpenAI-compatible endpoint for model listing.
        # The response is only an availability signal; model metadata stays in our registry.
        url = f"https://bedrock-mantle.{credentials.aws_region}.api.aws/v1/models"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    url,
                    headers={"Authorization": f"Bearer {credentials.api_key}"},
                )
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPStatusError as exc:
            raise BedrockModelDiscoveryError(
                f"Bedrock model discovery failed with HTTP {exc.response.status_code}."
            ) from exc
        except httpx.TimeoutException as exc:
            raise BedrockModelDiscoveryError(
                "Bedrock model discovery timed out for API key credentials.",
                status_code=504,
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise BedrockModelDiscoveryError("Bedrock model discovery failed for API key credentials.") from exc

        raw_models = body.get("data") if isinstance(body, dict) else None
        if not isinstance(raw_models, list):
            raise BedrockModelDiscoveryError("Bedrock model discovery response did not include a model list.")

        discovered: list[BedrockDiscoveredModel] = []
        for entry in raw_models:
            if not isinstance(entry, dict):
                continue
            raw_model_id = entry.get("id")
            if not isinstance(raw_model_id, str) or not raw_model_id:
                continue
            model_id = bedrock_model_id_from_provider_id(raw_model_id)
            if not _is_supported_bedrock_model(model_id):
                continue
            discovered.append(BedrockDiscoveredModel(id=model_id))
        return sort_bedrock_discovered_models(discovered)

    def _discover_bedrock_foundation_models_sync(
        self,
        credentials: BedrockCredentialPayload,
    ) -> list[BedrockDiscoveredModel]:
        client_kwargs: dict[str, str] = {"region_name": credentials.aws_region}
        if credentials.aws_access_key_id:
            client_kwargs["aws_access_key_id"] = credentials.aws_access_key_id
        if credentials.aws_secret_access_key:
            client_kwargs["aws_secret_access_key"] = credentials.aws_secret_access_key
        if credentials.aws_session_token:
            client_kwargs["aws_session_token"] = credentials.aws_session_token

        try:
            client = boto3.client("bedrock", **client_kwargs)
            response = client.list_foundation_models()
        except NoCredentialsError as exc:
            raise BedrockModelDiscoveryError("Bedrock AWS credentials are unavailable for model discovery.") from exc
        except (BotoCoreError, ClientError) as exc:
            raise BedrockModelDiscoveryError("Bedrock model discovery failed for AWS credentials.") from exc

        raw_models = response.get("modelSummaries")
        if not isinstance(raw_models, list):
            raise BedrockModelDiscoveryError(
                "Bedrock foundation-model discovery response did not include modelSummaries."
            )

        discovered: list[BedrockDiscoveredModel] = []
        for summary in raw_models:
            if not isinstance(summary, dict):
                continue
            raw_model_id = summary.get("modelId")
            if not isinstance(raw_model_id, str) or not raw_model_id:
                continue
            output_modalities = self._bedrock_string_set(
                summary.get("outputModalities"),
                "outputModalities",
                raw_model_id,
            )
            if output_modalities and "TEXT" not in output_modalities:
                continue
            inference_types = self._bedrock_string_set(
                summary.get("inferenceTypesSupported"),
                "inferenceTypesSupported",
                raw_model_id,
            )
            if inference_types and "ON_DEMAND" not in inference_types:
                continue
            lifecycle = summary.get("modelLifecycle")
            if isinstance(lifecycle, dict) and lifecycle.get("status") == "LEGACY":
                continue
            if not self._bedrock_foundation_model_is_available(client, raw_model_id):
                continue
            model_id = bedrock_model_id_from_provider_id(raw_model_id)
            if not _is_supported_bedrock_model(model_id):
                continue
            discovered.append(BedrockDiscoveredModel(id=model_id))
        discovered.extend(self._discover_bedrock_inference_profiles_sync(client))
        return sort_bedrock_discovered_models(discovered)

    def _discover_bedrock_model_targets_sync(
        self,
        credentials: BedrockCredentialPayload,
        target_model_ids: Collection[str],
    ) -> list[BedrockDiscoveredModel]:
        """Discover only the exact Bedrock routes requested by the caller.

        Runtime selectors already know their candidate IDs. Scanning the full
        foundation catalog (and checking every model serially) cannot complete
        inside the bounded picker deadline and proves facts about unrelated
        models. Exact profile and foundation-model APIs provide bounded,
        credential-scoped control-plane evidence. They do not prove the
        separate ``InvokeModel`` permission; the runtime call remains the
        authoritative authorization check.
        """
        client_kwargs: dict[str, str] = {"region_name": credentials.aws_region}
        if credentials.aws_access_key_id:
            client_kwargs["aws_access_key_id"] = credentials.aws_access_key_id
        if credentials.aws_secret_access_key:
            client_kwargs["aws_secret_access_key"] = credentials.aws_secret_access_key
        if credentials.aws_session_token:
            client_kwargs["aws_session_token"] = credentials.aws_session_token
        try:
            client = boto3.client("bedrock", **client_kwargs)
        except NoCredentialsError as exc:
            raise BedrockModelDiscoveryError("Bedrock AWS credentials are unavailable for model discovery.") from exc
        except (BotoCoreError, ClientError) as exc:
            raise BedrockModelDiscoveryError("Bedrock model discovery failed for AWS credentials.") from exc

        profile_targets: set[str] = set()
        foundation_targets: dict[str, str] = {}
        for model_id in sorted(set(target_model_ids)):
            if not _is_supported_bedrock_model(model_id):
                continue
            raw_model_id = model_id.removeprefix(f"{BEDROCK_PROVIDER_ID}/")
            if self._is_profile_target(model_id):
                profile_targets.add(model_id)
                continue
            foundation_targets[raw_model_id] = model_id

        discovered = (
            [model for model in self._discover_bedrock_inference_profiles_sync(client) if model.id in profile_targets]
            if profile_targets
            else []
        )
        if len(foundation_targets) > _BEDROCK_FOUNDATION_ACCESS_TARGET_MAX:
            raise BedrockModelDiscoveryError(
                "Bedrock foundation-model access verification exceeded the bounded target limit."
            )
        if foundation_targets:
            with ThreadPoolExecutor(
                max_workers=min(_BEDROCK_FOUNDATION_ACCESS_CONCURRENCY, len(foundation_targets))
            ) as executor:
                availability = executor.map(
                    lambda raw_id: self._bedrock_foundation_model_is_available(client, raw_id),
                    foundation_targets,
                )
                discovered.extend(
                    BedrockDiscoveredModel(id=foundation_targets[raw_id])
                    for raw_id, available in zip(foundation_targets, availability, strict=True)
                    if available
                )
        return sort_bedrock_discovered_models(discovered)

    def _discover_bedrock_inference_profiles_sync(self, client: Any) -> list[BedrockDiscoveredModel]:
        """Return exact active profile IDs visible to these credentials.

        Foundation-model visibility is not evidence that a cross-region
        inference profile such as ``us.anthropic.*`` is available. Bedrock's
        ListInferenceProfiles is credential- and region-scoped, so it is
        useful route-discovery evidence. AWS evaluates ``InvokeModel`` and
        ``InvokeModelWithResponseStream`` separately at runtime.
        """
        list_profiles = getattr(client, "list_inference_profiles", None)
        if not callable(list_profiles):
            # Older SDKs cannot establish exact profile access. They may still
            # discover foundation models, but profile IDs remain unavailable.
            return []

        discovered: list[BedrockDiscoveredModel] = []
        next_token: str | None = None
        while True:
            request: dict[str, Any] = {"maxResults": 1000}
            if next_token is not None:
                request["nextToken"] = next_token
            try:
                response = list_profiles(**request)
            except (BotoCoreError, ClientError) as exc:
                raise BedrockModelDiscoveryError(
                    "Bedrock inference-profile discovery failed for AWS credentials."
                ) from exc
            summaries = response.get("inferenceProfileSummaries") if isinstance(response, dict) else None
            if not isinstance(summaries, list):
                raise BedrockModelDiscoveryError(
                    "Bedrock inference-profile discovery response did not include inferenceProfileSummaries."
                )
            for summary in summaries:
                if not isinstance(summary, dict) or summary.get("status") != "ACTIVE":
                    continue
                raw_profile_id = summary.get("inferenceProfileId")
                if not isinstance(raw_profile_id, str) or not raw_profile_id:
                    continue
                model_id = bedrock_model_id_from_provider_id(raw_profile_id)
                if _is_supported_bedrock_model(model_id):
                    discovered.append(BedrockDiscoveredModel(id=model_id))
            raw_next_token = response.get("nextToken")
            if raw_next_token is None:
                break
            if not isinstance(raw_next_token, str) or not raw_next_token:
                raise BedrockModelDiscoveryError("Bedrock inference-profile discovery returned an invalid nextToken.")
            next_token = raw_next_token
        return discovered

    @staticmethod
    def _bedrock_foundation_model_is_available(client: Any, model_id: str) -> bool:
        get_availability = getattr(client, "get_foundation_model_availability", None)
        if not callable(get_availability):
            raise ValueError("Bedrock model availability API is not available in the configured AWS SDK.")
        try:
            response = get_availability(modelId=model_id)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _BEDROCK_TARGET_UNAVAILABLE_ERROR_CODES:
                return False
            raise ValueError(f"Bedrock model availability check failed for {model_id!r}.") from exc
        except BotoCoreError as exc:
            raise ValueError(f"Bedrock model availability check failed for {model_id!r}.") from exc
        if not isinstance(response, dict):
            raise ValueError("Bedrock model availability response must be an object.")

        authorization_status = response.get("authorizationStatus")
        if isinstance(authorization_status, str) and authorization_status != "AUTHORIZED":
            return False
        entitlement_availability = response.get("entitlementAvailability")
        if isinstance(entitlement_availability, str) and entitlement_availability != "AVAILABLE":
            return False
        region_availability = response.get("regionAvailability")
        if isinstance(region_availability, str) and region_availability != "AVAILABLE":
            return False
        agreement_availability = response.get("agreementAvailability")
        if isinstance(agreement_availability, dict):
            agreement_status = agreement_availability.get("status")
            if isinstance(agreement_status, str) and agreement_status != "AVAILABLE":
                return False
        return True
