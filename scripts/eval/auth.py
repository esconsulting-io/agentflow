"""Resolve product-worker credentials without loading a replay engine or developer dotenv files."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import os
from typing import Literal, cast

import httpx

DEFAULT_AUTH_MODE = os.environ.get("EVAL_AUTH_MODE", "auto")
TENANT_HEADER = "x-agentflow-tenant"
USER_ID_HEADER = "x-agentflow-user-id"


@dataclass(frozen=True)
class EvalRequestAuth:
    """Resolved auth configuration for eval HTTP calls."""

    mode: str
    token: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    tenant: str | None = None
    user_id: str | None = None


def _first_non_empty(*values: str | None) -> str | None:
    """Return the first non-empty string from the provided values."""
    for value in values:
        if isinstance(value, str):
            normalized = value.strip()
            if normalized:
                return normalized
    return None


def _first_env(*keys: str) -> str | None:
    """Return the first non-empty environment variable value for the provided keys."""
    return _first_non_empty(*(os.getenv(key) for key in keys))


def _default_user_auth_token() -> str | None:
    """Return the default bearer token for user-auth eval runs."""
    return _first_env("EVAL_AUTH_TOKEN", "BEARER_TOKEN")


def _default_m2m_token_url() -> str | None:
    """Derive the Auth0 client-credentials token URL from explicit config or issuer/domain."""
    explicit = _first_env("EVAL_M2M_TOKEN_URL", "AUTH0_M2M_TOKEN_URL")
    if explicit:
        return explicit

    issuer = _first_env("AUTH0_M2M_ISSUER", "AUTH0_ISSUER")
    if issuer:
        return issuer.rstrip("/") + "/oauth/token"

    domain = _first_env("AUTH0_DOMAIN")
    if domain:
        return f"https://{domain.rstrip('/')}/oauth/token"

    return None


def _normalize_auth0_domain(domain: str) -> str:
    stripped = domain.strip().rstrip("/")
    if not stripped:
        raise ValueError("Auth0 domain cannot be empty")
    if stripped.startswith("https://"):
        return stripped
    if stripped.startswith("http://"):
        return "https://" + stripped[len("http://") :]
    return f"https://{stripped}"


def _m2m_config_from_args(args: argparse.Namespace) -> dict[str, str | None]:
    """Collect M2M auth config from CLI args with environment fallbacks."""
    return {
        "token": _first_non_empty(getattr(args, "auth_token", None), _first_env("EVAL_M2M_TOKEN", "EVAL_AUTH_TOKEN")),
        "token_url": _first_non_empty(getattr(args, "m2m_token_url", None), _default_m2m_token_url()),
        "domain": _first_non_empty(
            getattr(args, "m2m_auth0_domain", None),
            _first_env("AGENTFLOW_M2M_AUTH0_DOMAIN", "AUTH0_M2M_DOMAIN", "AUTH0_DOMAIN"),
        ),
        "client_id": _first_non_empty(
            getattr(args, "m2m_client_id", None),
            _first_env(
                "AGENTFLOW_M2M_AUTH0_CLIENT_ID",
                "EVAL_M2M_CLIENT_ID",
                "AUTH0_M2M_CLIENT_ID",
                "AUTH0_CLIENT_ID",
            ),
        ),
        "client_secret": _first_non_empty(
            getattr(args, "m2m_client_secret", None),
            _first_env(
                "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET",
                "EVAL_M2M_CLIENT_SECRET",
                "AUTH0_M2M_CLIENT_SECRET",
                "AUTH0_CLIENT_SECRET",
            ),
        ),
        "audience": _first_non_empty(
            getattr(args, "m2m_audience", None),
            _first_env(
                "AGENTFLOW_M2M_AUTH0_AUDIENCE",
                "EVAL_M2M_AUDIENCE",
                "AUTH0_M2M_AUDIENCE",
                "AUTH0_AUDIENCE",
            ),
        ),
        "scope": _first_non_empty(
            getattr(args, "m2m_scope", None),
            _first_env("EVAL_M2M_SCOPE", "AUTH0_M2M_REQUIRED_SCOPE"),
        ),
        "tenant": _first_non_empty(getattr(args, "m2m_tenant", None), _first_env("EVAL_M2M_TENANT")),
        "user_id": _first_non_empty(getattr(args, "m2m_user_id", None), _first_env("EVAL_M2M_USER_ID")),
        "tenant_param_name": _first_non_empty(
            getattr(args, "m2m_tenant_param_name", None),
            _first_env("AGENTFLOW_M2M_TENANT_PARAM_NAME", "EVAL_M2M_TENANT_PARAM_NAME"),
        )
        or "tenant",
    }


def _resolve_requested_auth_mode(args: argparse.Namespace, m2m_config: dict[str, str | None]) -> str:
    """Resolve the auth mode for eval replay, preferring M2M when fully configured."""
    requested_mode = (getattr(args, "auth_mode", DEFAULT_AUTH_MODE) or DEFAULT_AUTH_MODE).strip().lower()
    if requested_mode != "auto":
        return requested_mode

    has_m2m_identity = bool(m2m_config.get("tenant") and m2m_config.get("user_id"))
    has_m2m_token = bool(m2m_config.get("token"))
    has_domain_minting_config = all(m2m_config.get(key) for key in ("domain", "client_id", "client_secret", "audience"))
    has_token_url_minting_config = all(
        m2m_config.get(key) for key in ("token_url", "client_id", "client_secret", "audience")
    )
    if has_m2m_identity and (has_m2m_token or has_domain_minting_config or has_token_url_minting_config):
        return "m2m"

    if _first_non_empty(getattr(args, "auth_token", None), _default_user_auth_token()):
        return "user"

    return "none"


def _require_m2m_keys(
    m2m_config: dict[str, str | None],
    *,
    keys: tuple[str, ...],
    hint: str,
) -> None:
    """Raise a uniform error when required M2M config keys are unset."""
    missing = [key for key in keys if not m2m_config.get(key)]
    if missing:
        raise ValueError(f"M2M auth mode requires: {', '.join(missing)}. {hint}")


async def _mint_m2m_token(
    client: httpx.AsyncClient,
    *,
    token_url: str,
    client_id: str,
    client_secret: str,
    audience: str,
    scope: str | None = None,
    extra_payload: dict[str, str] | None = None,
    encoding: Literal["form", "json"] = "form",
    timeout: float = 30.0,
) -> str:
    """Exchange client credentials for an Auth0 machine token.

    `encoding="form"` is the OAuth2 RFC default and what Auth0 documents.
    `encoding="json"` exists for tenant-aware grants where the IdP-side
    rule expects a JSON body.

    `extra_payload` carries IdP-specific fields (e.g. a `tenant`
    parameter on the tenant-scoped Auth0 grant); they're merged into the
    request body next to the standard client-credentials fields.
    """
    payload: dict[str, str] = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "audience": audience,
    }
    if scope:
        payload["scope"] = scope
    if extra_payload:
        payload.update(extra_payload)

    try:
        if encoding == "json":
            resp = await client.post(token_url, json=payload, timeout=timeout)
        else:
            resp = await client.post(
                token_url,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=timeout,
            )
    except httpx.HTTPError as exc:
        raise ValueError(f"Failed to mint M2M token from {token_url}: {exc}") from exc

    if resp.status_code != 200:
        raise ValueError(f"Failed to mint M2M token from {token_url}: HTTP {resp.status_code} — {resp.text[:200]}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise ValueError(f"Auth0 token endpoint returned invalid JSON for {token_url}") from exc

    access_token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError(f"Auth0 token endpoint response missing access_token for {token_url}")
    return access_token.strip()


async def _resolve_eval_auth(client: httpx.AsyncClient, args: argparse.Namespace) -> EvalRequestAuth:
    """Resolve bearer token and headers for eval HTTP requests."""
    m2m_config = _m2m_config_from_args(args)
    mode = _resolve_requested_auth_mode(args, m2m_config)

    if mode == "dev-bypass":
        return EvalRequestAuth(mode="dev-bypass")

    if mode == "none":
        return EvalRequestAuth(mode="none")

    if mode == "user":
        auth_token = _first_non_empty(getattr(args, "auth_token", None), _default_user_auth_token())
        return EvalRequestAuth(mode="user", token=auth_token)

    if mode != "m2m":
        raise ValueError(f"Unsupported auth mode '{mode}'")

    _require_m2m_keys(
        m2m_config,
        keys=("tenant", "user_id"),
        hint="Set --m2m-tenant / --m2m-user-id or EVAL_M2M_TENANT / EVAL_M2M_USER_ID.",
    )
    tenant = cast(str, m2m_config["tenant"])
    user_id = cast(str, m2m_config["user_id"])
    scope = m2m_config.get("scope")

    provided_m2m_token = m2m_config.get("token")
    if provided_m2m_token:
        return EvalRequestAuth(
            mode="m2m",
            token=provided_m2m_token,
            headers={TENANT_HEADER: tenant, USER_ID_HEADER: user_id},
            tenant=tenant,
            user_id=user_id,
        )

    if m2m_config.get("domain"):
        _require_m2m_keys(
            m2m_config,
            keys=("client_id", "client_secret", "audience"),
            hint="Set the Auth0 client credentials or provide EVAL_M2M_TOKEN.",
        )
        token_url = f"{_normalize_auth0_domain(cast(str, m2m_config['domain']))}/oauth/token"
        extra_payload = {(m2m_config["tenant_param_name"] or "tenant"): tenant}
        encoding: Literal["form", "json"] = "json"
    else:
        _require_m2m_keys(
            m2m_config,
            keys=("token_url", "client_id", "client_secret", "audience"),
            hint=(
                "Set EVAL_M2M_TOKEN for a pre-minted machine token, or provide client-credentials "
                "config via EVAL_M2M_CLIENT_ID / EVAL_M2M_CLIENT_SECRET / EVAL_M2M_AUDIENCE."
            ),
        )
        token_url = cast(str, m2m_config["token_url"])
        extra_payload = None
        encoding = "form"

    token = await _mint_m2m_token(
        client,
        token_url=token_url,
        client_id=cast(str, m2m_config["client_id"]),
        client_secret=cast(str, m2m_config["client_secret"]),
        audience=cast(str, m2m_config["audience"]),
        scope=scope,
        extra_payload=extra_payload,
        encoding=encoding,
    )

    return EvalRequestAuth(
        mode="m2m",
        token=token,
        headers={TENANT_HEADER: tenant, USER_ID_HEADER: user_id},
        tenant=tenant,
        user_id=user_id,
    )
