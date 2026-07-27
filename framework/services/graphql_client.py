from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import time
from typing import Any

from dotenv import dotenv_values, load_dotenv
import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    RetryError,
    retry_if_exception_type,
    retry_if_result,
    stop_after_attempt,
    wait_exponential_jitter,
)

from framework.base_client import BaseClientSingleton, client
from framework.context.tool_context import get_auth_principal, get_bearer_token, get_tenant_id, get_user_id
from framework.exceptions import ToolError
from framework.security.redaction import redact_text, redact_value

logger = logging.getLogger(__name__)
telemetry_logger = logging.getLogger("agent_framework")

# Core API audit subject for tenant-scoped service principals (raw id; not afp:).
# Matches api SYSTEM_USER_EMAILS[0] used for automation writes.
SERVICE_PRINCIPAL_CORE_API_ACTOR_ID = "system@syncly.us"

# Connect/write/pool kept tight (5s) since GraphQL endpoints are inside the
# tenant network. Read tolerates slow resolvers (30s) without freezing the
# pool. Pool capacities sized for fan-out under load (100 total / 20 idle).
_CONNECT_TIMEOUT = 5.0
_READ_TIMEOUT = 30.0
_WRITE_TIMEOUT = 5.0
_POOL_TIMEOUT = 5.0
_MAX_CONNECTIONS = 100
_MAX_KEEPALIVE_CONNECTIONS = 20

# Retry policy: 3 attempts (1 initial + 2 retries) keeps tail latency bounded
# while still absorbing transient network/upstream blips. Exponential jitter
# spreads retry storms across pods. Cap at 8s so the slowest path (3 attempts
# + 2 backoffs) stays well under tool execution budgets.
_RETRY_MAX_ATTEMPTS = 3
_RETRY_INITIAL_BACKOFF = 0.5
_RETRY_MAX_BACKOFF = 8.0
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_SERVICE_UNAVAILABLE_ERROR_TYPES = frozenset(
    {
        "GRAPHQL_AUTH_ERROR",
        "GRAPHQL_CONFIGURATION_ERROR",
        "GRAPHQL_PROFILE_NOT_CONFIGURED",
        "GRAPHQL_RETRY_EXHAUSTED",
        "GRAPHQL_TRANSPORT_ERROR",
    }
)


def _redact_graphql_body(value: Any) -> Any:
    return redact_value(value, max_depth=4, max_items=25, max_string=1000)


def _redact_graphql_message(value: Any) -> str:
    return redact_text(str(value), max_chars=500)


class GraphQLClientError(ToolError):
    """Raised when a GraphQL request fails after all retry attempts."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        attempts: int,
        last_status: int | None = None,
    ) -> None:
        merged_details: dict[str, Any] = {"attempts": attempts}
        if last_status is not None:
            merged_details["last_status"] = last_status
        if details:
            merged_details.update(details)
        super().__init__(
            message=message,
            tool_name="graphql_client",
            details=merged_details,
            is_retryable=True,
            error_type="GRAPHQL_RETRY_EXHAUSTED",
        )
        self.attempts = attempts
        self.last_status = last_status


def is_graphql_service_unavailable_error(exc: ToolError) -> bool:
    """Return whether a GraphQL failure means the optional service cannot serve the request.

    Transport, authentication, and profile configuration failures are dependency
    availability problems. GraphQL schema/errors and malformed success responses are
    upstream contract failures instead and callers should report them as bad gateways.
    """
    if exc.tool_name != "graphql_client":
        return False
    if exc.is_retryable is True or exc.error_type in _SERVICE_UNAVAILABLE_ERROR_TYPES:
        return True
    if exc.error_type != "GRAPHQL_HTTP_ERROR":
        return False

    http_status = exc.details.get("http_status") if isinstance(exc.details, dict) else None
    if http_status is None:
        return False
    if isinstance(http_status, bool) or not isinstance(http_status, int):
        return False
    return http_status in {401, 403, 404, 408, 425, 429} or http_status >= 500


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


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
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=_CONNECT_TIMEOUT,
                read=_READ_TIMEOUT,
                write=_WRITE_TIMEOUT,
                pool=_POOL_TIMEOUT,
            ),
            limits=httpx.Limits(
                max_connections=_MAX_CONNECTIONS,
                max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS,
            ),
        )
        self._load_default_profile()
        self._load_named_profiles()

    def _load_default_profile(self) -> None:
        base_url = os.getenv("GRAPHQL_DEFAULT_URL") or os.getenv("TASKS_GRAPHQL_URL")
        token = os.getenv("GRAPHQL_DEFAULT_BEARER_TOKEN") or os.getenv("BEARER_TOKEN")
        if base_url:
            self._profiles["default"] = GraphQLProfile(base_url=base_url, bearer_token=token or "")

    def _load_named_profiles(self) -> None:
        # Scan env for GRAPHQL_<NAME>_URL and GRAPHQL_<NAME>_BEARER_TOKEN pairs.
        # The default profile is owned solely by _load_default_profile so the
        # named pass never re-derives or clobbers it (its token may arrive via
        # request context/proxy auth rather than a static env token).
        for key, value in os.environ.items():
            if not key.startswith("GRAPHQL_") or not key.endswith("_URL"):
                continue
            name = key[len("GRAPHQL_") : -len("_URL")].lower()
            if name == "default":
                continue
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
                error_type="GRAPHQL_PROFILE_NOT_CONFIGURED",
            )
        return self._profiles[profile_key]

    async def execute(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        idempotent: bool,
        profile: str | None = None,
        bearer_token_override: str | None = None,
        prefer_internal_auth: bool = False,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        from framework.evals.context import guard_business_egress

        guard_business_egress(boundary="graphql_client", operation=operation_name)
        if max_attempts is None:
            attempt_limit = _RETRY_MAX_ATTEMPTS
        elif isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        else:
            attempt_limit = max_attempts

        prof = self._get_profile(profile)

        payload: dict[str, Any] = {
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

        try:
            tenant_id = get_tenant_id()
            user_id = get_user_id()
            context_bearer = get_bearer_token()
        except (RuntimeError, LookupError):
            tenant_id = None
            user_id = None
            context_bearer = None

        context_bearer_token = (
            context_bearer.strip() if isinstance(context_bearer, str) and context_bearer.strip() else None
        )
        internal_api_token = get_internal_api_token()
        has_tenant = isinstance(tenant_id, str) and bool(tenant_id.strip())
        # A service/system principal authenticates for the whole tenant. Its
        # canonical ``user_id`` is a service id, not a person — do not treat it as
        # a delegated human internal-proxy actor. Service calls still send
        # ``snc-userid=system@syncly.us`` for Core API audit fields.
        principal = get_auth_principal()
        is_service_principal = principal is not None and principal.principal_kind in ("service", "system")
        has_internal_context = (
            has_tenant and isinstance(user_id, str) and bool(user_id.strip()) and not is_service_principal
        )
        has_service_context = has_tenant and is_service_principal
        use_internal_proxy = False

        if prefer_internal_auth and not (has_internal_context or has_service_context):
            raise ToolError(
                message="GraphQL internal proxy auth requires tenant and user context",
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                },
                is_retryable=False,
                error_type="GRAPHQL_AUTH_ERROR",
            )

        if prefer_internal_auth:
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
            # If we have tenant+user (or tenant-scoped service) context but no bearer,
            # require internal proxy auth.
            if (has_internal_context or has_service_context) and not token_override and not context_bearer_token:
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

        # Resolve which auth source supplied the token so credential issues are
        # diagnosable. Log the path NAME only — never the token value.
        if use_internal_proxy:
            auth_path = "internal_proxy"
        elif token_override is not None:
            auth_path = "bearer_override"
        elif context_bearer_token is not None:
            auth_path = "context_bearer"
        else:
            auth_path = "profile_token"
        logger.debug(f"GraphQL auth resolved: {operation_name} (profile={profile or 'default'}, auth_path={auth_path})")

        auth_scheme = os.getenv("GRAPHQL_AUTH_SCHEME", "Bearer").strip()
        headers = {
            "Authorization": f"{auth_scheme} {token.strip()}".strip(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        if (has_internal_context or has_service_context) and (
            use_internal_proxy or (bool(internal_api_token) and token.strip() == internal_api_token)
        ):
            headers["snc-tenant"] = tenant_id.strip()  # type: ignore[union-attr]
            if has_internal_context:
                headers["snc-userid"] = user_id.strip()  # type: ignore[union-attr]
            else:
                # Service principals have no delegated human. Core API mutations
                # that audit createdByUserId still require snc-userid — send the
                # platform system actor explicitly (no API-side fallback).
                headers["snc-userid"] = SERVICE_PRINCIPAL_CORE_API_ACTOR_ID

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
        request_start = time.perf_counter()
        attempt_count = 0

        def _emit_graphql_telemetry(status_code: int | None, *, success: bool) -> int:
            duration_ms = int((time.perf_counter() - request_start) * 1000)
            status_tag = str(status_code) if status_code is not None else "none"
            telemetry_logger.info(
                f"GraphQL response: {operation_name} "
                f"status={status_tag} duration_ms={duration_ms} attempts={attempt_count} auth_path={auth_path}"
            )
            try:
                from framework.observability.metrics import MetricsClient

                tags = [
                    f"operation:{operation_name or 'anonymous'}",
                    f"profile:{profile or 'default'}",
                    f"auth_path:{auth_path}",
                    f"status:{status_tag}",
                    f"success:{str(success).lower()}",
                    f"idempotent:{str(idempotent).lower()}",
                ]
                metrics = MetricsClient.get()
                metrics.histogram("graphql.request.duration_ms", duration_ms, tags=tags)
                metrics.increment("graphql.request.count", tags=tags)
            except Exception:  # noqa: BLE001 - telemetry must not affect GraphQL execution
                pass
            return duration_ms

        def _wait(retry_state: RetryCallState) -> float:
            # Honor Retry-After verbatim when the prior attempt produced a
            # response (mirrors PR #419's transport pattern). Cap at the
            # backoff ceiling so a misbehaving upstream cannot stall a tool.
            if retry_state.outcome is not None and not retry_state.outcome.failed:
                retry_after = _retry_after_seconds(retry_state.outcome.result())
                if retry_after is not None:
                    return min(retry_after, _RETRY_MAX_BACKOFF)
            return wait_exponential_jitter(
                initial=_RETRY_INITIAL_BACKOFF,
                max=_RETRY_MAX_BACKOFF,
            )(retry_state)

        response: httpx.Response
        retryable_exception_types: type[httpx.TransportError] | tuple[type[httpx.TransportError], ...]
        retryable_exception_types = httpx.TransportError if idempotent else (httpx.ConnectError, httpx.ConnectTimeout)
        retryable_statuses = _RETRYABLE_STATUSES if idempotent else frozenset()
        try:
            async for attempt in AsyncRetrying(
                retry=(
                    retry_if_exception_type(retryable_exception_types)
                    | retry_if_result(lambda r: r.status_code in retryable_statuses)
                ),
                wait=_wait,
                stop=stop_after_attempt(attempt_limit),
                reraise=False,
            ):
                with attempt:
                    attempt_count = attempt.retry_state.attempt_number
                    # Per-request ``timeout`` only overrides the *read*
                    # deadline so callers can run long-tail queries; passing
                    # a scalar to ``post(timeout=...)`` would replace ALL
                    # per-component timeouts on the client (connect, read,
                    # write, pool), losing the tight connect/pool bounds.
                    response = await self._http_client.post(
                        prof.base_url,
                        json=payload,
                        headers=headers,
                        timeout=httpx.Timeout(
                            connect=_CONNECT_TIMEOUT,
                            read=timeout,
                            write=_WRITE_TIMEOUT,
                            pool=_POOL_TIMEOUT,
                        ),
                    )
                # ``retry_if_result`` only fires when the call returned;
                # surface the response to tenacity so it can decide whether
                # to retry based on status code.
                outcome = attempt.retry_state.outcome
                if outcome is not None and not outcome.failed:
                    attempt.retry_state.set_result(response)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            duration_ms = _emit_graphql_telemetry(None, success=False)
            # Non-retryable httpx errors bypass tenacity's retry filter and
            # surface here directly. Preserve whether the failure is deployment
            # configuration, transport, or response decoding/request contract so
            # public callers do not infer availability from missing diagnostics.
            if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
                error_type = "GRAPHQL_CONFIGURATION_ERROR"
            elif isinstance(exc, httpx.TransportError):
                error_type = "GRAPHQL_TRANSPORT_ERROR"
            else:
                error_type = "GRAPHQL_HTTP_ERROR"
            logger.error(f"HTTP error during GraphQL request: {exc}")
            raise ToolError(
                message=f"GraphQL request failed: {exc}",
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                    "duration_ms": duration_ms,
                    "attempts": attempt_count,
                    "auth_path": auth_path,
                },
                is_retryable=False,
                error_type=error_type,
            ) from exc
        except RetryError as exc:
            last = exc.last_attempt
            if last.failed:
                inner = last.exception()
                duration_ms = _emit_graphql_telemetry(None, success=False)
                logger.error(f"HTTP error during GraphQL request after retries: {inner}")
                raise GraphQLClientError(
                    message=f"GraphQL request failed after {attempt_limit} attempt(s): {inner}",
                    details={
                        "operation": operation_name,
                        "profile": profile or "default",
                        "url": prof.base_url,
                        "duration_ms": duration_ms,
                        "auth_path": auth_path,
                    },
                    attempts=attempt_limit,
                ) from inner
            response = last.result()
            duration_ms = _emit_graphql_telemetry(response.status_code, success=False)
            logger.error(
                f"GraphQL retry exhausted with retryable status={response.status_code} operation_name={operation_name}",
            )
            try:
                error_body: Any = response.json()
            except (ValueError, KeyError):
                error_body = response.text
            redacted_error_body = _redact_graphql_body(error_body)
            raise GraphQLClientError(
                message=(
                    f"GraphQL request returned retryable status {response.status_code} after {attempt_limit} attempt(s)"
                ),
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                    "response": redacted_error_body,
                    "duration_ms": duration_ms,
                    "auth_path": auth_path,
                },
                attempts=attempt_limit,
                last_status=response.status_code,
            ) from exc

        graphql_duration_ms = _emit_graphql_telemetry(response.status_code, success=response.status_code == 200)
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
                        error_message = f"GraphQL error ({response.status_code}): {_redact_graphql_message(first_msg)}"

            redacted_error_body = _redact_graphql_body(error_body)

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
                    logger.error(f"GRAPHQL UNAUTHENTICATED - Please sign in again. Details: {redacted_error_body}")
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
                        logger.error(f"GRAPHQL TOKEN EXPIRED - Authentication failed. Details: {redacted_error_body}")
                        logger.error(
                            "   To fix: Generate a new JWT token and update GRAPHQL_DEFAULT_BEARER_TOKEN in .env"
                        )
                        error_message += " - TOKEN EXPIRED: Generate new JWT token and update .env"

            logger.error(f"{error_message} - {redacted_error_body}")
            raise ToolError(
                message=error_message,
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                    "response": redacted_error_body,
                    "http_status": response.status_code,
                    "duration_ms": graphql_duration_ms,
                    "attempts": attempt_count,
                    "auth_path": auth_path,
                },
                is_retryable=False,
                error_type="GRAPHQL_HTTP_ERROR",
            )

        data = response.json()

        if isinstance(data, dict) and data.get("errors"):
            errors = data.get("errors", [])
            redacted_errors = _redact_graphql_body(errors)

            # Check for authentication errors in GraphQL error response
            if isinstance(errors, list) and any(
                isinstance(e, dict)
                and isinstance(e.get("extensions"), dict)
                and str(e.get("extensions", {}).get("code", "")).upper() == "UNAUTHENTICATED"
                for e in errors
            ):
                logger.error(f"GRAPHQL UNAUTHENTICATED - Please sign in again. Errors: {redacted_errors}")
                raise ToolError(
                    message="Please sign in again.",
                    tool_name="graphql_client",
                    details={
                        "operation": operation_name,
                        "profile": profile or "default",
                        "errors": redacted_errors,
                        "auth_code": "UNAUTHENTICATED",
                    },
                    is_retryable=False,
                    error_type="GRAPHQL_AUTH_ERROR",
                )

            error_messages = (
                [str(error.get("message", "")).lower() for error in errors if isinstance(error, dict)]
                if isinstance(errors, list)
                else []
            )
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
                logger.error(f"GRAPHQL AUTHENTICATION ERROR - Token expired or invalid. Errors: {redacted_errors}")
                logger.error("To fix: Update GRAPHQL_DEFAULT_BEARER_TOKEN in your .env file with a fresh JWT token")
                raise ToolError(
                    message="GraphQL authentication failed - token may be expired",
                    tool_name="graphql_client",
                    details={
                        "operation": operation_name,
                        "profile": profile or "default",
                        "errors": redacted_errors,
                        "solution": "Update GRAPHQL_DEFAULT_BEARER_TOKEN in .env file",
                    },
                    is_retryable=False,
                    error_type="GRAPHQL_AUTH_ERROR",
                )
            else:
                logger.error(f"GraphQL responded with errors: {redacted_errors}")
                # Log full error details for debugging
                for i, error in enumerate(redacted_errors if isinstance(redacted_errors, list) else []):
                    logger.error(f"  Error {i + 1}: {json.dumps(error, indent=2)}")

            first_error_message = "Unknown"
            if isinstance(errors, list) and errors:
                first_error = errors[0]
                if isinstance(first_error, dict):
                    first_error_message = first_error.get("message", "Unknown error")
            redacted_first_error_message = _redact_graphql_message(first_error_message)
            raise ToolError(
                message=(f"GraphQL responded with errors: {redacted_first_error_message}"),
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                    "errors": redacted_errors,
                },
                is_retryable=False,
                error_type="GRAPHQL_ERRORS",
            )

        if not isinstance(data, dict) or "data" not in data:
            raise ToolError(
                message="GraphQL response missing 'data' envelope",
                tool_name="graphql_client",
                details={
                    "operation": operation_name,
                    "profile": profile or "default",
                    "url": prof.base_url,
                },
                is_retryable=False,
                error_type="GRAPHQL_MALFORMED_RESPONSE",
            )
        return data["data"]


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


__all__ = [
    "GraphQLClient",
    "GraphQLClientError",
    "get_graphql_client",
    "get_internal_api_token",
    "is_graphql_service_unavailable_error",
]
