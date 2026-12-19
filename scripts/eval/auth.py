"""Resolve product-worker credentials without loading a replay engine or developer dotenv files."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import os
import sys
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


# Canonical eval M2M settings (frozen in the ES-1129 contract, section 4.3) mapped to the deprecated names each one
# replaces. Legacy names keep working with a warning; setting a legacy name together with its canonical replacement
# fails instead of silently picking one.
_LEGACY_ENV_NAMES: dict[str, tuple[str, ...]] = {
    "EVAL_M2M_TOKEN_URL": (
        "AGENTFLOW_M2M_AUTH0_DOMAIN",
        "AUTH0_M2M_DOMAIN",
        "AUTH0_DOMAIN",
        "AUTH0_M2M_TOKEN_URL",
        "AUTH0_M2M_ISSUER",
        "AUTH0_ISSUER",
    ),
    "EVAL_M2M_CLIENT_ID": ("AGENTFLOW_M2M_AUTH0_CLIENT_ID", "AUTH0_M2M_CLIENT_ID", "AUTH0_CLIENT_ID"),
    "EVAL_M2M_CLIENT_SECRET": (
        "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET",
        "AUTH0_M2M_CLIENT_SECRET",
        "AUTH0_CLIENT_SECRET",
    ),
    "EVAL_M2M_AUDIENCE": ("AGENTFLOW_M2M_AUTH0_AUDIENCE", "AUTH0_M2M_AUDIENCE", "AUTH0_AUDIENCE"),
    "EVAL_M2M_SCOPE": ("AUTH0_M2M_REQUIRED_SCOPE",),
    "EVAL_M2M_TENANT_PARAM_NAME": ("AGENTFLOW_M2M_TENANT_PARAM_NAME",),
}
_LEGACY_DOMAIN_ENV_NAMES = ("AGENTFLOW_M2M_AUTH0_DOMAIN", "AUTH0_M2M_DOMAIN", "AUTH0_DOMAIN")
_LEGACY_ISSUER_ENV_NAMES = ("AUTH0_M2M_ISSUER", "AUTH0_ISSUER")
_TOKEN_ENCODINGS: tuple[Literal["form", "json"], ...] = ("form", "json")


def _set_env(keys: tuple[str, ...]) -> list[str]:
    """Return the names in ``keys`` whose environment value is non-empty."""
    return [key for key in keys if _first_env(key)]


def _check_legacy_env() -> None:
    """Fail when a legacy name is set with its canonical replacement; otherwise warn about legacy names in use."""
    conflicts: list[str] = []
    in_use: list[str] = []
    for canonical, legacy_names in _LEGACY_ENV_NAMES.items():
        legacy_set = _set_env(legacy_names)
        if not legacy_set:
            continue
        if _first_env(canonical):
            conflicts.append(f"{canonical} and {', '.join(legacy_set)}")
        in_use.extend(f"{name} (use {canonical})" for name in legacy_set)
    if conflicts:
        raise ValueError(
            "Eval M2M auth is configured with both canonical and deprecated names: "
            + "; ".join(conflicts)
            + ". Unset the deprecated names for the eval runner process (in a shell shared with the AgentFlow "
            "server, AUTH0_* are the server's own settings)."
        )
    if in_use:
        print(f"WARNING: deprecated eval M2M auth variables in use: {'; '.join(in_use)}.", file=sys.stderr)


def _legacy_token_url() -> tuple[str | None, bool]:
    """Derive the token URL from deprecated variables; the flag marks the legacy domain-derived tenant grant."""
    domain = _first_env(*_LEGACY_DOMAIN_ENV_NAMES)
    if domain:
        return f"{_normalize_legacy_domain(domain)}/oauth/token", True

    explicit = _first_env("AUTH0_M2M_TOKEN_URL")
    if explicit:
        return explicit, False

    issuer = _first_env(*_LEGACY_ISSUER_ENV_NAMES)
    if issuer:
        return issuer.rstrip("/") + "/oauth/token", False

    return None, False


def _normalize_legacy_domain(domain: str) -> str:
    stripped = domain.strip().rstrip("/")
    if not stripped:
        raise ValueError("The deprecated identity-provider domain cannot be empty")
    if stripped.startswith("https://"):
        return stripped
    if stripped.startswith("http://"):
        return "https://" + stripped[len("http://") :]
    return f"https://{stripped}"


def _token_encoding(explicit: str | None, *, legacy_domain: bool) -> Literal["form", "json"]:
    """Return the token request encoding: RFC 6749 form unless configured, or JSON for the legacy domain grant."""
    if explicit is None:
        return "json" if legacy_domain else "form"
    for encoding in _TOKEN_ENCODINGS:
        if explicit == encoding:
            return encoding
    raise ValueError(f"EVAL_M2M_TOKEN_ENCODING must be 'form' or 'json', not {explicit!r}")


def _m2m_config_from_args(args: argparse.Namespace) -> dict[str, str | None]:
    """Collect M2M auth config from CLI args, canonical EVAL_M2M_* variables and deprecated fallbacks."""
    token = _first_non_empty(getattr(args, "auth_token", None), _first_env("EVAL_M2M_TOKEN", "EVAL_AUTH_TOKEN"))
    if token is None:
        # A pre-minted token never reads the minting variables, so only check them when they are used.
        _check_legacy_env()
    token_url = _first_non_empty(getattr(args, "m2m_token_url", None), _first_env("EVAL_M2M_TOKEN_URL"))
    legacy_domain = False
    if token_url is None:
        token_url, legacy_domain = _legacy_token_url()
    tenant_param_name = _first_env("EVAL_M2M_TENANT_PARAM_NAME", "AGENTFLOW_M2M_TENANT_PARAM_NAME")
    if legacy_domain and tenant_param_name is None:
        # The legacy domain-derived grant always sent the tenant in the token request body.
        tenant_param_name = "tenant"
    return {
        "token": token,
        "token_url": token_url,
        "token_encoding": (
            None if token else _token_encoding(_first_env("EVAL_M2M_TOKEN_ENCODING"), legacy_domain=legacy_domain)
        ),
        "client_id": _first_non_empty(
            getattr(args, "m2m_client_id", None),
            _first_env("EVAL_M2M_CLIENT_ID", *_LEGACY_ENV_NAMES["EVAL_M2M_CLIENT_ID"]),
        ),
        "client_secret": _first_non_empty(
            getattr(args, "m2m_client_secret", None),
            _first_env("EVAL_M2M_CLIENT_SECRET", *_LEGACY_ENV_NAMES["EVAL_M2M_CLIENT_SECRET"]),
        ),
        "audience": _first_non_empty(
            getattr(args, "m2m_audience", None),
            _first_env("EVAL_M2M_AUDIENCE", *_LEGACY_ENV_NAMES["EVAL_M2M_AUDIENCE"]),
        ),
        "scope": _first_non_empty(
            getattr(args, "m2m_scope", None),
            _first_env("EVAL_M2M_SCOPE", *_LEGACY_ENV_NAMES["EVAL_M2M_SCOPE"]),
        ),
        "tenant": _first_non_empty(getattr(args, "m2m_tenant", None), _first_env("EVAL_M2M_TENANT")),
        "user_id": _first_non_empty(getattr(args, "m2m_user_id", None), _first_env("EVAL_M2M_USER_ID")),
        "tenant_param_name": _first_non_empty(getattr(args, "m2m_tenant_param_name", None), tenant_param_name),
    }


def _requested_auth_mode(args: argparse.Namespace) -> str:
    return (getattr(args, "auth_mode", DEFAULT_AUTH_MODE) or DEFAULT_AUTH_MODE).strip().lower()


def _resolve_requested_auth_mode(args: argparse.Namespace, m2m_config: dict[str, str | None]) -> str:
    """Resolve the auth mode for eval replay, preferring M2M when fully configured."""
    requested_mode = _requested_auth_mode(args)
    if requested_mode != "auto":
        return requested_mode

    has_m2m_identity = bool(m2m_config.get("tenant") and m2m_config.get("user_id"))
    has_m2m_token = bool(m2m_config.get("token"))
    has_minting_config = all(m2m_config.get(key) for key in ("token_url", "client_id", "client_secret"))
    if has_m2m_identity and (has_m2m_token or has_minting_config):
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
    audience: str | None = None,
    scope: str | None = None,
    extra_payload: dict[str, str] | None = None,
    encoding: Literal["form", "json"] = "form",
    timeout: float = 30.0,
) -> str:
    """Exchange OAuth2 client credentials for a machine access token.

    `encoding="form"` is the RFC 6749 format that every standard identity provider accepts.
    `encoding="json"` exists for identity providers whose tenant-aware grant expects a JSON body.

    `audience` is sent only when configured; several providers reject or ignore it.
    `extra_payload` carries provider-specific fields (e.g. a `tenant` parameter on a tenant-scoped grant); they are
    merged into the request body next to the standard client-credentials fields.
    """
    payload: dict[str, str] = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if audience:
        payload["audience"] = audience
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
        raise ValueError(f"Token endpoint returned invalid JSON for {token_url}") from exc

    access_token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError(f"Token endpoint response missing access_token for {token_url}")
    return access_token.strip()


async def _resolve_eval_auth(client: httpx.AsyncClient, args: argparse.Namespace) -> EvalRequestAuth:
    """Resolve bearer token and headers for eval HTTP requests."""
    # Only M2M resolution reads the M2M variables, so a user or dev-bypass run is not blocked by them.
    m2m_config = _m2m_config_from_args(args) if _requested_auth_mode(args) in {"auto", "m2m"} else {}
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
    headers = {TENANT_HEADER: tenant, USER_ID_HEADER: user_id}

    provided_m2m_token = m2m_config.get("token")
    if provided_m2m_token:
        return EvalRequestAuth(mode="m2m", token=provided_m2m_token, headers=headers, tenant=tenant, user_id=user_id)

    _require_m2m_keys(
        m2m_config,
        keys=("token_url", "client_id", "client_secret"),
        hint=(
            "Set EVAL_M2M_TOKEN for a pre-minted machine token, or set EVAL_M2M_TOKEN_URL / EVAL_M2M_CLIENT_ID / "
            "EVAL_M2M_CLIENT_SECRET (and optionally EVAL_M2M_AUDIENCE / EVAL_M2M_SCOPE) for your identity provider's "
            "client-credentials grant."
        ),
    )
    tenant_param_name = m2m_config.get("tenant_param_name")
    token = await _mint_m2m_token(
        client,
        token_url=cast(str, m2m_config["token_url"]),
        client_id=cast(str, m2m_config["client_id"]),
        client_secret=cast(str, m2m_config["client_secret"]),
        audience=m2m_config.get("audience"),
        scope=m2m_config.get("scope"),
        extra_payload={tenant_param_name: tenant} if tenant_param_name else None,
        encoding=cast(Literal["form", "json"], m2m_config["token_encoding"]),
    )

    return EvalRequestAuth(mode="m2m", token=token, headers=headers, tenant=tenant, user_id=user_id)
