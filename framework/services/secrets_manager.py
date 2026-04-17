"""AWS Secrets Manager integration for platform-default LLM API keys."""

import asyncio
import json
import os
import threading
import time

import boto3
from botocore.exceptions import ClientError

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

VALID_PROVIDERS = {"openai", "anthropic", "google", "xai"}

_NEGATIVE_CACHE_TTL = 60  # seconds — avoid hammering AWS on known-missing secrets


class SecretsManagerService:
    """
    Manages platform-default LLM API keys from AWS Secrets Manager with caching.

    These are the platform's default API keys used as fallback when tenants
    don't provide their own keys. Stored in AWS Secrets Manager for security.
    """

    def __init__(self):
        self.region = os.getenv("AWS_REGION", "us-east-1")
        self.environment = os.getenv("ENVIRONMENT", "dev")
        self.client = None
        self._client_lock = threading.Lock()
        self._cache: dict[str, str] = {}
        self._negative_cache: dict[str, float] = {}

    def _get_client(self):
        """Lazily initialize Secrets Manager client to avoid boto3 setup during service construction."""
        if self.client is None:
            with self._client_lock:
                if self.client is None:
                    self.client = boto3.client("secretsmanager", region_name=self.region)
        return self.client

    async def get_api_key(self, provider: str) -> str | None:
        """
        Get platform-default API key for provider from AWS Secrets Manager.

        Secret format: syncly/{environment}/llm/{provider}
        Secret value: {"api_key": "sk-..."}

        Caches successful results permanently (per process lifetime) and
        failed lookups for _NEGATIVE_CACHE_TTL seconds. Uses a thread pool
        for the blocking boto3 call to avoid stalling the event loop.
        """
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider}. Must be one of {VALID_PROVIDERS}")

        if provider in self._cache:
            return self._cache[provider]

        neg_expiry = self._negative_cache.get(provider)
        if neg_expiry is not None and time.monotonic() < neg_expiry:
            return None

        result = await asyncio.to_thread(self._fetch_secret, provider)

        if result is not None:
            self._cache[provider] = result
        else:
            self._negative_cache[provider] = time.monotonic() + _NEGATIVE_CACHE_TTL

        return result

    def _fetch_secret(self, provider: str) -> str | None:
        """Synchronous boto3 fetch — always called via asyncio.to_thread."""
        secret_name = f"syncly/{self.environment}/llm/{provider}"

        try:
            response = self._get_client().get_secret_value(SecretId=secret_name)
            secret = json.loads(response["SecretString"])
            api_key = secret.get("api_key")
            if not api_key:
                logger.warning(f"No api_key field found in secret {secret_name}")
                return None
            return api_key

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "Unknown")
            if error_code == "ResourceNotFoundException":
                logger.debug(f"Secret not found: {secret_name}")
            elif error_code == "AccessDeniedException":
                logger.error(f"Access denied to secret {secret_name}. Check AWS permissions.")
            else:
                logger.error(f"AWS error fetching secret {secret_name}: {error_code} - {e}")
            return None

        except (ValueError, TypeError, RuntimeError) as e:
            logger.error(f"Unexpected error fetching secret for {provider}: {type(e).__name__}: {e}")
            return None

    def invalidate_cache(self):
        """Clear cached secrets to force refresh"""
        self._cache.clear()
        self._negative_cache.clear()
        logger.info("Secrets cache invalidated")
