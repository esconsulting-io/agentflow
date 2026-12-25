"""AWS Secrets Manager integration for platform-default LLM API keys."""

import asyncio
import json
import threading
import time

from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError

from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import settings
from agentflow_core.llm.providers.bedrock_identity import create_aws_client
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.async_tasks import fire_and_forget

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


class PlatformSecretUnavailable(RuntimeError):
    """Configured platform credential authority is unavailable; never select another payer implicitly.

    ``no_aws_credentials`` is True only when boto3 resolved no credential source at all (``NoCredentialsError``):
    Secrets Manager was never reached, so ``secrets_manager_then_environment`` may treat it as absence.
    """

    def __init__(self, message: str, *, no_aws_credentials: bool = False) -> None:
        super().__init__(message)
        self.no_aws_credentials = no_aws_credentials


# Set once the process has warned that it skipped Secrets Manager.
NO_AWS_CREDENTIALS_WARNED = threading.Event()


class SecretsManagerService:
    """
    Manages platform-default LLM API keys from AWS Secrets Manager with caching.

    These are the platform's default API keys used as fallback when tenants
    don't provide their own keys. Stored in AWS Secrets Manager for security.
    """

    def __init__(self):
        self.region = settings.AWS_REGION
        self.environment = settings.ENVIRONMENT
        self.bedrock_api_key_secret_id = settings.BEDROCK_API_KEY_SECRET_ID.strip()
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
                    self.client = create_aws_client("secretsmanager", region_name=self.region)
        return self.client

    def _cache_fetch_result(self, provider: str, result: str | None) -> None:
        cache_time = time.monotonic()
        if result is not None:
            self._cache[provider] = (result, cache_time + settings.SECRETS_CACHE_TTL_SEC)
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
            fire_and_forget(cleanup, description=f"secrets manager in-flight fetch cleanup ({provider})")
        except RuntimeError:
            cleanup.close()

    async def get_api_key(self, provider: str) -> str | None:
        """
        Get platform-default API key for provider from AWS Secrets Manager.

        Secret format: {AGENTFLOW_SECRET_PREFIX}/{environment}/llm/{provider}
        Secret value: {"api_key": "sk-..."}
        Bedrock is opt-in via BEDROCK_API_KEY_SECRET_ID; without it, return
        None so callers can use AWS credential-chain authentication.

        Caches successful results for ``SECRETS_CACHE_TTL_SEC`` seconds (one hour by default) and genuinely missing
        secrets for ``_NEGATIVE_CACHE_TTL`` seconds. TTL on positive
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
        secret_prefix = settings.AGENTFLOW_SECRET_PREFIX.strip("/") or "agentflow"
        secret_name = f"{secret_prefix}/{self.environment}/llm/{provider}"
        if provider == "bedrock":
            if not self.bedrock_api_key_secret_id:
                return None
            secret_name = self.bedrock_api_key_secret_id

        try:
            response = self._get_client().get_secret_value(SecretId=secret_name)
            secret = json.loads(response["SecretString"])
            if not isinstance(secret, dict):
                raise ValueError("Platform secret must contain an API key object")
            api_key = secret.get("api_key")
            if not isinstance(api_key, str) or not api_key.strip():
                raise ValueError("Platform secret must contain a non-empty API key")
            return api_key.strip()
        except ClientError as error:
            error_code = error.response.get("Error", {}).get("Code", "Unknown")
            if error_code == "ResourceNotFoundException":
                logger.debug("Configured secret not found", event="secrets_manager.secret_not_found")
                return None
            logger.error(
                "Configured platform secret unavailable",
                event="secrets_manager.aws_error",
                exc_info=False,
                data={"error_type": type(error).__name__},
            )
            raise PlatformSecretUnavailable("Platform credential authority is unavailable") from error
        except NoCredentialsError as error:
            # Logged by the caller: it is absence under secrets_manager_then_environment, an outage otherwise.
            raise PlatformSecretUnavailable(
                "Platform credential authority is unavailable: no AWS credentials were found for Secrets Manager. "
                "Set PLATFORM_LLM_API_KEY_SOURCE=environment to use provider keys from the environment.",
                no_aws_credentials=True,
            ) from error
        except (BotoCoreError, KeyError, ValueError, TypeError, RuntimeError) as error:
            logger.error(
                "Configured platform secret unavailable",
                event="secrets_manager.fetch_failed",
                exc_info=False,
                data={"error_type": type(error).__name__},
            )
            raise PlatformSecretUnavailable("Platform credential authority is unavailable") from error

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
    """Select the declared platform key source; only genuine absence permits the legacy environment fallback."""
    if provider not in VALID_PROVIDERS:
        raise ValueError("Unsupported platform credential provider")
    source = settings.PLATFORM_LLM_API_KEY_SOURCE
    if source != "environment":
        try:
            api_key = await secrets_manager.get_api_key(provider)
        except PlatformSecretUnavailable as error:
            if not error.no_aws_credentials:
                raise
            # No AWS credential source exists, so Secrets Manager was skipped rather than failing. Only the
            # environment fallback may use that; strict sources and an empty environment stay unavailable.
            environment_value = _platform_environment_key(provider) if source != "secrets_manager" else None
            if environment_value is None:
                logger.error(
                    "Configured platform secret unavailable",
                    event="secrets_manager.fetch_failed",
                    exc_info=False,
                    data={"error_type": "NoCredentialsError"},
                )
                raise
            _warn_secrets_manager_skipped()
            return environment_value
        if api_key is not None:
            return api_key
        if source == "secrets_manager":
            return None
    return _platform_environment_key(provider)


def _platform_environment_key(provider: str) -> str | None:
    environment_name = _PLATFORM_PROVIDER_API_KEY_ENV_NAMES.get(provider)
    environment_value = envvars.read_env(environment_name, "").strip() if environment_name else ""
    return environment_value or None


def _warn_secrets_manager_skipped() -> None:
    if NO_AWS_CREDENTIALS_WARNED.is_set():
        return
    NO_AWS_CREDENTIALS_WARNED.set()
    logger.warning(
        "No AWS credentials exist; skipped Secrets Manager and used the environment platform key",
        event="secrets_manager.skipped_no_aws_credentials",
    )
