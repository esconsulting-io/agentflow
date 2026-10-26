"""AWS Secrets Manager integration for platform-default LLM API keys."""

import asyncio
import json
import os
import threading
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

VALID_PROVIDERS = {"openai", "anthropic", "google", "xai", "bedrock", "openrouter", "cohere"}

_PLATFORM_PROVIDER_API_KEY_ENV_NAMES = {
    "cohere": "COHERE_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "xai": "XAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}

_NEGATIVE_CACHE_TTL = 60  # seconds — avoid hammering AWS on known-missing secrets
_POSITIVE_CACHE_TTL = int(os.getenv("SECRETS_CACHE_TTL_SEC", "3600"))
"""Positive cache TTL for platform API keys. Defaults to 1 hour so that
rotating a secret in AWS Secrets Manager propagates without a redeploy.
Previously this was process-lifetime which meant key rotation required
a rolling restart of every agentflow worker."""


class SecretsManagerService:
    """
    Manages platform-default LLM API keys from AWS Secrets Manager with caching.

    These are the platform's default API keys used as fallback when tenants
    don't provide their own keys. Stored in AWS Secrets Manager for security.
    """

    def __init__(self):
        self.region = os.getenv("AWS_REGION", "us-east-1")
        self.environment = os.getenv("ENVIRONMENT", "dev")
        self.bedrock_api_key_secret_id = os.getenv("BEDROCK_API_KEY_SECRET_ID", "").strip()
        self.client = None
        self._client_lock = threading.Lock()
        self._inflight_fetch_lock = asyncio.Lock()
        self._inflight_fetches: dict[str, asyncio.Task[str | None]] = {}
        self._cache: dict[str, tuple[str, float]] = {}
        self._negative_cache: dict[str, float] = {}

    def _get_client(self):
        """Lazily initialize Secrets Manager client to avoid boto3 setup during service construction."""
        if self.client is None:
            with self._client_lock:
                if self.client is None:
                    self.client = boto3.client("secretsmanager", region_name=self.region)
        return self.client

    def _cache_fetch_result(self, provider: str, result: str | None) -> None:
        cache_time = time.monotonic()
        if result is not None:
            self._cache[provider] = (result, cache_time + _POSITIVE_CACHE_TTL)
            self._negative_cache.pop(provider, None)
        else:
            self._cache.pop(provider, None)
            self._negative_cache[provider] = cache_time + _NEGATIVE_CACHE_TTL

    async def _finish_inflight_fetch(self, provider: str, task: asyncio.Task[str | None]) -> None:
        async with self._inflight_fetch_lock:
            if self._inflight_fetches.get(provider) is not task:
                return
            self._inflight_fetches.pop(provider, None)
            if task.cancelled():
                return
            try:
                result = task.result()
            except (BotoCoreError, ClientError, ValueError, TypeError, RuntimeError):
                return
            self._cache_fetch_result(provider, result)

    def _schedule_inflight_fetch_cleanup(self, provider: str, task: asyncio.Task[str | None]) -> None:
        loop = task.get_loop()
        if loop.is_closed():
            return
        cleanup = self._finish_inflight_fetch(provider, task)
        try:
            loop.create_task(cleanup)
        except RuntimeError:
            cleanup.close()

    async def get_api_key(self, provider: str) -> str | None:
        """
        Get platform-default API key for provider from AWS Secrets Manager.

        Secret format: {AGENTFLOW_SECRET_PREFIX}/{environment}/llm/{provider}
        Secret value: {"api_key": "sk-..."}
        Bedrock is opt-in via BEDROCK_API_KEY_SECRET_ID; without it, return
        None so callers can use AWS credential-chain authentication.

        Caches successful results for ``_POSITIVE_CACHE_TTL`` seconds (1 hour
        default, tunable via SECRETS_CACHE_TTL_SEC env var) and failed
        lookups for ``_NEGATIVE_CACHE_TTL`` seconds. TTL on positive
        entries means rotating a secret propagates without a redeploy.
        Uses a thread pool for the blocking boto3 call to avoid stalling
        the event loop.
        """
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider}. Must be one of {VALID_PROVIDERS}")
        # Bedrock normally authenticates through AWS's default credential chain.
        # Only probe Secrets Manager when an API-key secret is explicitly configured.
        if provider == "bedrock" and not self.bedrock_api_key_secret_id:
            return None

        now = time.monotonic()
        cached = self._cache.get(provider)
        if cached is not None:
            value, expiry = cached
            if now < expiry:
                return value
            # Expired — fall through to re-fetch.
            self._cache.pop(provider, None)

        neg_expiry = self._negative_cache.get(provider)
        if neg_expiry is not None and now < neg_expiry:
            return None

        async with self._inflight_fetch_lock:
            now = time.monotonic()
            cached = self._cache.get(provider)
            if cached is not None:
                value, expiry = cached
                if now < expiry:
                    return value
                self._cache.pop(provider, None)

            neg_expiry = self._negative_cache.get(provider)
            if neg_expiry is not None and now < neg_expiry:
                return None

            task = self._inflight_fetches.get(provider)
            if task is None:
                task = asyncio.create_task(asyncio.to_thread(self._fetch_secret, provider))
                self._inflight_fetches[provider] = task
                task.add_done_callback(
                    lambda completed_task, provider=provider: self._schedule_inflight_fetch_cleanup(
                        provider,
                        completed_task,
                    )
                )

        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                await self._finish_inflight_fetch(provider, task)

    def _fetch_secret(self, provider: str) -> str | None:
        """Synchronous boto3 fetch — always called via asyncio.to_thread."""
        secret_prefix = os.getenv("AGENTFLOW_SECRET_PREFIX", "agentflow").strip("/") or "agentflow"
        secret_name = f"{secret_prefix}/{self.environment}/llm/{provider}"
        if provider == "bedrock":
            if not self.bedrock_api_key_secret_id:
                return None
            secret_name = self.bedrock_api_key_secret_id

        try:
            response = self._get_client().get_secret_value(SecretId=secret_name)
            secret = json.loads(response["SecretString"])
            api_key = secret.get("api_key")
            if not api_key:
                logger.warning(
                    "No api_key field found in configured secret",
                    event="secrets_manager.api_key_missing",
                )
                return None
            return api_key

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "Unknown")
            if error_code == "ResourceNotFoundException":
                logger.debug("Configured secret not found", event="secrets_manager.secret_not_found")
            elif error_code == "AccessDeniedException":
                logger.error(
                    "Access denied to configured secret. Check AWS permissions.",
                    event="secrets_manager.access_denied",
                )
            else:
                logger.error(
                    "AWS error fetching configured secret",
                    event="secrets_manager.aws_error",
                    data={"error_code": error_code, "error_type": type(e).__name__},
                )
            return None

        except BotoCoreError as e:
            logger.warning(
                "AWS unavailable while fetching configured secret",
                event="secrets_manager.aws_unavailable",
                data={"error_type": type(e).__name__},
            )
            return None

        except (ValueError, TypeError, RuntimeError) as e:
            logger.error(
                "Unexpected error fetching configured secret",
                event="secrets_manager.fetch_failed",
                data={"error_type": type(e).__name__},
            )
            return None

    def invalidate_cache(self):
        """Clear cached secrets to force refresh.

        In-flight fetch tasks are not cancelled so active requests can finish.
        Their completion path writes to cache only when the task is still the
        active entry in ``_inflight_fetches``; clearing the dict prevents stale
        results from repopulating the cache after invalidation.
        """
        self._inflight_fetches.clear()
        self._cache.clear()
        self._negative_cache.clear()
        logger.info("Secrets cache invalidated")


async def resolve_platform_provider_api_key(
    provider: str,
    *,
    secrets_manager: SecretsManagerService,
) -> str | None:
    """Resolve one installation platform key from AWS first, then its local env fallback."""
    try:
        api_key = await secrets_manager.get_api_key(provider)
    except ValueError:
        api_key = None
    if api_key and api_key.strip():
        return api_key.strip()
    environment_name = _PLATFORM_PROVIDER_API_KEY_ENV_NAMES.get(provider)
    environment_value = os.getenv(environment_name, "").strip() if environment_name else ""
    return environment_value or None
