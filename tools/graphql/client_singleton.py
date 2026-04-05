from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values, load_dotenv

from framework.base_client import BaseClientSingleton, client
from framework.exceptions import ToolError

logger = logging.getLogger(__name__)


def _get_local_api_env_path() -> Path | None:
    try:
        return Path(__file__).resolve().parents[4] / "api" / ".env"
    except IndexError:
        return None


def get_internal_api_token() -> str:
    token = (os.getenv("INTERNAL_API_TOKEN") or "").strip()
    if token:
        return token

    api_env_path = _get_local_api_env_path()
    if api_env_path is None or not api_env_path.is_file():
        return ""

    try:
        api_env = dotenv_values(api_env_path)
    except (OSError, ValueError):
        return ""

    token_value = api_env.get("INTERNAL_API_TOKEN")
    if not isinstance(token_value, str):
        return ""

    token = token_value.strip()
    if not token:
        return ""

    os.environ["INTERNAL_API_TOKEN"] = token
    return token


@dataclass
class GraphQLProfile:
    base_url: str
    bearer_token: str


class GraphQLClient:
    """
    Generic async GraphQL client supporting multiple profiles via environment variables.

    Profiles and env var mapping:
      - default profile:
          TASKS_GRAPHQL_URL, BEARER_TOKEN (or GRAPHQL_DEFAULT_URL, GRAPHQL_DEFAULT_BEARER_TOKEN)
      - named profile "X":
          GRAPHQL_X_URL, GRAPHQL_X_BEARER_TOKEN
    """

    def __init__(self) -> None:
        load_dotenv(override=True)
        self._profiles: dict[str, GraphQLProfile] = {}
        self._http_client = httpx.AsyncClient()
        self._load_default_profile()
        self._load_named_profiles()

    def _load_default_profile(self) -> None:
        base_url = os.getenv("GRAPHQL_DEFAULT_URL") or os.getenv("TASKS_GRAPHQL_URL")
        token = os.getenv("GRAPHQL_DEFAULT_BEARER_TOKEN") or os.getenv("BEARER_TOKEN")
        if base_url:
            self._profiles["default"] = GraphQLProfile(base_url=base_url, bearer_token=token or "")

    def _load_named_profiles(self) -> None:
        # Scan env for GRAPHQL_<NAME>_URL and GRAPHQL_<NAME>_BEARER_TOKEN pairs
        for key, value in os.environ.items():
            if not key.startswith("GRAPHQL_") or not key.endswith("_URL"):
                continue
            name = key[len("GRAPHQL_") : -len("_URL")].lower()
            url = value
            token_key = f"GRAPHQL_{name.upper()}_BEARER_TOKEN"
            token = os.getenv(token_key)
            if url and token:
                self._profiles[name] = GraphQLProfile(base_url=url, bearer_token=token)

    def _get_profile(self, profile: str | None) -> GraphQLProfile:
        profile_key = (profile or "default").lower()
        if profile_key not in self._profiles:
            raise ToolError(
                message=f"GraphQL profile '{profile_key}' is not configured",
                tool_name="graphql_client",
                details={"available_profiles": list(self._profiles.keys())},
                is_retryable=False,
            )
        return self._profiles[profile_key]

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        profile: str | None = None,
        bearer_token_override: str | None = None,
        prefer_internal_auth: bool = False,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        prof = self._get_profile(profile)

        payload = {
            "query": query,
        }
        # Only add operationName and variables if they have values
        if operation_name:
            payload["operationName"] = operation_name
        if variables:
            payload["variables"] = variables

        # Auth precedence:
        # 1) explicit bearer override
        # 2) bearer token from request context
        # 3) internal proxy auth (tenant+user headers + INTERNAL_API_TOKEN)
        # 4) configured profile token
        token_override = (
            bearer_token_override.strip()
            if isinstance(bearer_token_override, str) and bearer_token_override.strip()
            else None
        )

        tenant_id: str | None = None
        user_id: str | None = None
        context_bearer: str | None = None
        try:
            from framework.context.tool_context import (
                get_bearer_token,
                get_tenant_id,
                get_user_id,
            )

            tenant_id = get_tenant_id()
            user_id = get_user_id()
            context_bearer = get_bearer_token()
        except (ImportError, RuntimeError, LookupError):
            tenant_id = None
            user_id = None
            context_bearer = None

        context_bearer_token = (
            context_bearer.strip() if isinstance(context_bearer, str) and context_bearer.strip() else None
        )
        internal_api_token = get_internal_api_token()
        has_internal_context = (
            isinstance(tenant_id, str)
            and bool(tenant_id.strip())
            and isinstance(user_id, str)
            and bool(user_id.strip())
        )
        use_internal_proxy = False

        if prefer_internal_auth and has_internal_context:
            if not internal_api_token:
                raise ToolError(
                    message="INTERNAL_API_TOKEN is required for GraphQL internal proxy auth",
                    tool_name="graphql_client",
                    details={
                        "operation": operation_name,
                        "profile": profile or "default",
                        "url": prof.base_url,
                    },
                    is_retryable=False,
                    error_type="GRAPHQL_AUTH_ERROR",
                )
            token = internal_api_token
            use_internal_proxy = True
        else:
            token = token_override or context_bearer_token or prof.bearer_token

            # Journey/internal runs must not silently fall back to profile bearer tokens.
            # If we have tenant+user context but no bearer, require internal proxy auth.
            if has_internal_context and not token_override and not context_bearer_token:
                if not internal_api_token:
                    raise ToolError(
                        message="INTERNAL_API_TOKEN is required for GraphQL internal proxy auth",
                        tool_name="graphql_client",
                        details={
                            "operation": operation_name,
                            "profile": profile or "default",
                            "url": prof.base_url,
                        },
                        is_retryable=False,
                        error_type="GRAPHQL_AUTH_ERROR",
                    )
                token = internal_api_token
                use_internal_proxy = True

        if not isinstance(token, str) or not token.strip():
            raise ToolError(
                message="No GraphQL authentication token available",
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                },
                is_retryable=False,
                error_type="GRAPHQL_AUTH_ERROR",
            )

        auth_scheme = os.getenv("GRAPHQL_AUTH_SCHEME", "Bearer").strip()
        headers = {
            "Authorization": f"{auth_scheme} {token.strip()}".strip(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        if has_internal_context and (
            use_internal_proxy or (bool(internal_api_token) and token.strip() == internal_api_token)
        ):
            headers["snc-tenant"] = tenant_id.strip()  # type: ignore[union-attr]
            headers["snc-userid"] = user_id.strip()  # type: ignore[union-attr]

        # Optional API key header support
        api_key = os.getenv("GRAPHQL_API_KEY")
        if api_key:
            headers["x-api-key"] = api_key

        # Optional additional headers from env (JSON string)
        extra_headers_env = os.getenv("GRAPHQL_EXTRA_HEADERS")
        if extra_headers_env:
            try:
                env_headers = json.loads(extra_headers_env)
                if isinstance(env_headers, dict):
                    # Normalize keys to strings
                    headers.update({str(k): str(v) for k, v in env_headers.items()})
            except (ValueError, TypeError):
                # Silently ignore malformed env to avoid breaking requests
                pass
        if extra_headers:
            headers.update(extra_headers)

        logger.info(f"GraphQL request: {operation_name} (profile={profile or 'default'}, url={prof.base_url})")

        try:
            response = await self._http_client.post(prof.base_url, json=payload, headers=headers, timeout=timeout)
        except httpx.HTTPError as e:
            logger.error(f"HTTP error during GraphQL request: {e}")
            raise ToolError(
                message=f"HTTP error during GraphQL request: {e}",
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                },
                is_retryable=True,
                error_type="HTTP_ERROR",
            ) from e

        if response.status_code != 200:
            try:
                error_body: Any = response.json()
            except (ValueError, KeyError):
                error_body = response.text

            # Check for authentication errors and provide clearer messaging
            error_message = f"GraphQL request failed: {response.status_code}"

            # Surface the actual GraphQL error message so the LLM agent can self-correct.
            if isinstance(error_body, dict):
                gql_errors = error_body.get("errors")
                if isinstance(gql_errors, list) and gql_errors:
                    first_msg = gql_errors[0].get("message", "") if isinstance(gql_errors[0], dict) else ""
                    if first_msg:
                        error_message = f"GraphQL error ({response.status_code}): {first_msg}"

            if response.status_code == 401:
                error_message += " - UNAUTHORIZED: Check your GraphQL credentials (token may be expired)"
                logger.error("🚨 GRAPHQL AUTHENTICATION FAILED - Token likely expired or invalid")
                logger.error("   To fix: Update GRAPHQL_DEFAULT_BEARER_TOKEN in your .env file")
            elif response.status_code == 500 and isinstance(error_body, dict):
                # Some GraphQL servers return 500 with GraphQL-layer auth errors.
                errors = error_body.get("errors")
                unauthenticated = isinstance(errors, list) and any(
                    isinstance(e, dict)
                    and isinstance(e.get("extensions"), dict)
                    and str(e.get("extensions", {}).get("code", "")).upper() == "UNAUTHENTICATED"
                    for e in errors
                )
                if unauthenticated:
                    logger.error("🚨 GRAPHQL UNAUTHENTICATED - Please sign in again.")
                    logger.error("   Error details:", error_body)
                    error_message += " - UNAUTHENTICATED: Please sign in again."
                else:
                    # Check for common authentication error patterns
                    error_text = str(error_body).lower()
                    if any(
                        keyword in error_text
                        for keyword in [
                            "sign in",
                            "unauthenticated",
                            "invalid token",
                            "expired",
                        ]
                    ):
                        logger.error("🚨 GRAPHQL TOKEN EXPIRED - Authentication failed")
                        logger.error("   Error details:", error_body)
                        logger.error(
                            "   To fix: Generate a new JWT token and update GRAPHQL_DEFAULT_BEARER_TOKEN in .env"
                        )
                        error_message += " - TOKEN EXPIRED: Generate new JWT token and update .env"

            logger.error(f"{error_message} - {error_body}")
            raise ToolError(
                message=error_message,
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                    "response": error_body,
                    "http_status": response.status_code,
                },
                is_retryable=False,
                error_type="GRAPHQL_HTTP_ERROR",
            )

        data = response.json()

        if isinstance(data, dict) and data.get("errors"):
            errors = data.get("errors", [])

            # Check for authentication errors in GraphQL error response
            if isinstance(errors, list) and any(
                isinstance(e, dict)
                and isinstance(e.get("extensions"), dict)
                and str(e.get("extensions", {}).get("code", "")).upper() == "UNAUTHENTICATED"
                for e in errors
            ):
                logger.error("🚨 GRAPHQL UNAUTHENTICATED - Please sign in again.")
                logger.error("   GraphQL Errors:", errors)
                raise ToolError(
                    message="Please sign in again.",
                    tool_name="graphql_client",
                    details={
                        "operation": operation_name,
                        "profile": profile or "default",
                        "errors": errors,
                        "auth_code": "UNAUTHENTICATED",
                    },
                    is_retryable=False,
                    error_type="GRAPHQL_AUTH_ERROR",
                )

            error_messages = [str(error.get("message", "")).lower() for error in errors]
            combined_error_text = " ".join(error_messages)

            if any(
                keyword in combined_error_text
                for keyword in [
                    "sign in",
                    "unauthenticated",
                    "invalid token",
                    "expired",
                    "unauthorized",
                ]
            ):
                logger.error("🚨 GRAPHQL AUTHENTICATION ERROR - Token expired or invalid")
                logger.error("   GraphQL Errors:", errors)
                logger.error("   To fix: Update GRAPHQL_DEFAULT_BEARER_TOKEN in your .env file with a fresh JWT token")
                raise ToolError(
                    message="GraphQL authentication failed - token may be expired",
                    tool_name="graphql_client",
                    details={
                        "operation": operation_name,
                        "profile": profile or "default",
                        "errors": errors,
                        "solution": "Update GRAPHQL_DEFAULT_BEARER_TOKEN in .env file",
                    },
                    is_retryable=False,
                    error_type="GRAPHQL_AUTH_ERROR",
                )
            else:
                logger.error(f"GraphQL responded with errors: {errors}")
                # Log full error details for debugging
                for i, error in enumerate(errors):
                    logger.error(f"  Error {i + 1}: {json.dumps(error, indent=2)}")

            raise ToolError(
                message=(
                    "GraphQL responded with errors: "
                    f"{errors[0].get('message', 'Unknown error') if errors else 'Unknown'}"
                ),
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                    "errors": errors,
                },
                is_retryable=False,
                error_type="GRAPHQL_ERRORS",
            )

        return data.get("data", data)


@client(name="graphql")
class GraphQLClientSingleton(BaseClientSingleton[GraphQLClient]):
    """GraphQL client singleton (multi-profile)."""

    def __init__(self):
        super().__init__(GraphQLClient, name="graphql")

    async def _initialize(self) -> None:
        # Initialize immediately; configuration is via env
        try:
            self._instance = GraphQLClient()
            self._is_initialized = True
        except (RuntimeError, ValueError, OSError) as e:
            logger.error(f"Failed to initialize GraphQL client: {e}")
            self._instance = None


async def get_graphql_client() -> GraphQLClient | None:
    from framework.base_client import get_client

    return await get_client("graphql")


__all__ = ["get_graphql_client", "GraphQLClient", "get_internal_api_token"]
