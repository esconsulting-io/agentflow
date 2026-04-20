"""Auth strategies for the AgentFlow SDK.

Three modes match the server's auth model in
[framework/middleware/auth0_middleware.py](../framework/middleware/auth0_middleware.py):

- `UserBearer` — Auth0 user JWT, optionally with a refresh token.
- `M2MClientCredentials` — Auth0 client-credentials grant + `snc-tenant` and
  `snc-userid` headers (both required by the server's `_get_machine_principal`).
- `DevBypass` — no auth header. Only valid against a server with
  `DEV_AUTH_BYPASS=true`.

The `AuthStrategy` protocol is the contract every strategy honors. Profiles in
`~/.agentflow/credentials.toml` (managed by the CLI) encode the chosen strategy
and are loaded via `load_profile`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import threading
import time
import tomllib
from typing import Protocol

import httpx

logger = logging.getLogger("agentflow.auth")

DEFAULT_AUDIENCE = "https://api.useagentflow.co"
DEFAULT_AUTH0_DOMAIN = "useagentflow.us.auth0.com"
DEFAULT_CLI_CLIENT_ID_ENV = "AGENTFLOW_CLI_CLIENT_ID"
DEFAULT_CREDENTIALS_PATH = Path.home() / ".agentflow" / "credentials.toml"


class AuthStrategy(Protocol):
    """Pluggable auth contract.

    `headers()` returns the per-request auth headers, refreshing the underlying
    token if needed. `refresh()` is invoked by the transport on a 401 response.
    """

    async def headers(self) -> dict[str, str]: ...

    async def refresh(self) -> None: ...


class _CachedToken:
    """Thread-safe cache for a bearer token + expiry."""

    def __init__(self) -> None:
        self.token: str | None = None
        self.expires_at: float = 0.0
        self._lock = threading.Lock()

    def is_valid(self, skew: float = 60.0) -> bool:
        return self.token is not None and time.time() + skew < self.expires_at

    def set(self, token: str, expires_in: float) -> None:
        with self._lock:
            self.token = token
            self.expires_at = time.time() + expires_in


@dataclass
class UserBearer:
    """Auth0 user JWT (the common case for devs and notebooks)."""

    token: str
    refresh_token: str | None = None
    auth0_domain: str = DEFAULT_AUTH0_DOMAIN
    client_id: str | None = None

    async def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def refresh(self) -> None:
        if not self.refresh_token:
            return
        if not self.client_id:
            raise ValueError("client_id is required to refresh a user bearer token")
        async with httpx.AsyncClient(timeout=10.0) as http:
            response = await http.post(
                f"https://{self.auth0_domain}/oauth/token",
                json={
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                    "client_id": self.client_id,
                },
            )
            response.raise_for_status()
            data = response.json()
        self.token = data["access_token"]
        new_refresh = data.get("refresh_token")
        if new_refresh:
            self.refresh_token = new_refresh
        logger.debug("Refreshed user bearer token")


@dataclass
class M2MClientCredentials:
    """Auth0 client-credentials grant for machine principals.

    Both `tenant` and `on_behalf_of` are required by the server's
    `_get_machine_principal` (auth0_middleware.py:361-399). Construction fails
    fast if either is missing rather than waiting for the first request.
    """

    client_id: str
    client_secret: str
    tenant: str
    on_behalf_of: str
    audience: str = DEFAULT_AUDIENCE
    auth0_domain: str = DEFAULT_AUTH0_DOMAIN
    _token_cache: _CachedToken = field(default_factory=_CachedToken, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.client_id or not self.client_secret:
            raise ValueError("M2M auth requires both `client_id` and `client_secret`")
        if not self.tenant:
            raise ValueError("M2M auth requires `tenant` (matches the snc-tenant header)")
        if not self.on_behalf_of:
            raise ValueError("M2M auth requires `on_behalf_of` (sets the snc-userid header)")

    async def headers(self) -> dict[str, str]:
        if not self._token_cache.is_valid():
            await self.refresh()
        return {
            "Authorization": f"Bearer {self._token_cache.token}",
            "snc-tenant": self.tenant,
            "snc-userid": self.on_behalf_of,
        }

    async def refresh(self) -> None:
        async with httpx.AsyncClient(timeout=10.0) as http:
            response = await http.post(
                f"https://{self.auth0_domain}/oauth/token",
                json={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "audience": self.audience,
                },
            )
            response.raise_for_status()
            data = response.json()
        self._token_cache.set(data["access_token"], float(data.get("expires_in", 3600)))
        logger.debug("Refreshed M2M token (tenant=%s)", self.tenant)


@dataclass
class DevBypass:
    """No auth header. Only valid against a server with DEV_AUTH_BYPASS=true."""

    def __post_init__(self) -> None:
        if os.environ.get("AGENTFLOW_ENV") == "production":
            logger.warning("DevBypass is being used with AGENTFLOW_ENV=production")

    async def headers(self) -> dict[str, str]:
        return {}

    async def refresh(self) -> None:
        return None


@dataclass(frozen=True)
class Profile:
    """A resolved profile from credentials.toml."""

    name: str
    endpoint: str
    strategy: AuthStrategy


def load_profile(name: str, *, path: Path | None = None) -> Profile:
    """Load a profile from `~/.agentflow/credentials.toml` (or `path`)."""
    path = path or DEFAULT_CREDENTIALS_PATH
    if not path.exists():
        raise FileNotFoundError(f"Profile file not found: {path}")
    raw = tomllib.loads(path.read_text())
    profiles = raw.get("profiles", {})
    if name not in profiles:
        raise KeyError(f"Profile '{name}' not in {path}")
    cfg = profiles[name]
    endpoint = cfg["endpoint"]
    kind = cfg.get("strategy", "user")
    if kind == "user":
        strategy: AuthStrategy = UserBearer(
            token=cfg["api_key"],
            refresh_token=cfg.get("refresh_token"),
            client_id=cfg.get("client_id"),
        )
    elif kind == "m2m":
        secret_env = cfg.get("client_secret_env")
        secret = cfg.get("client_secret") or (os.environ.get(secret_env) if secret_env else None)
        if not secret:
            raise ValueError(
                f"Profile '{name}' is m2m but the client secret is missing "
                f"(set {secret_env} or `client_secret` in the profile)"
            )
        strategy = M2MClientCredentials(
            client_id=cfg["client_id"],
            client_secret=secret,
            tenant=cfg["tenant"],
            on_behalf_of=cfg["on_behalf_of"],
            audience=cfg.get("audience", DEFAULT_AUDIENCE),
        )
    elif kind == "dev":
        strategy = DevBypass()
    else:
        raise ValueError(f"Unknown strategy '{kind}' in profile '{name}'")
    return Profile(name=name, endpoint=endpoint, strategy=strategy)


def resolve_strategy(
    *,
    api_key: str | None = None,
    refresh_token: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    tenant: str | None = None,
    on_behalf_of: str | None = None,
    dev: bool = False,
    audience: str = DEFAULT_AUDIENCE,
    auth0_domain: str = DEFAULT_AUTH0_DOMAIN,
) -> AuthStrategy:
    """Pick the right auth strategy from constructor kwargs.

    The caller is responsible for resolving precedence (explicit > profile > env)
    before calling this; the function only inspects the values it's given.
    """
    if dev:
        return DevBypass()
    if client_id and client_secret:
        if not tenant:
            raise ValueError("M2M auth requires `tenant` (matches the snc-tenant header)")
        if not on_behalf_of:
            raise ValueError("M2M auth requires `on_behalf_of` (sets the snc-userid header)")
        return M2MClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            tenant=tenant,
            on_behalf_of=on_behalf_of,
            audience=audience,
            auth0_domain=auth0_domain,
        )
    if api_key:
        return UserBearer(
            token=api_key,
            refresh_token=refresh_token,
            client_id=client_id,
            auth0_domain=auth0_domain,
        )
    raise ValueError(
        "AgentFlow requires one of: api_key, (client_id + client_secret + tenant + on_behalf_of), or dev=True."
    )


__all__ = [
    "AuthStrategy",
    "UserBearer",
    "M2MClientCredentials",
    "DevBypass",
    "Profile",
    "load_profile",
    "resolve_strategy",
    "DEFAULT_AUDIENCE",
    "DEFAULT_AUTH0_DOMAIN",
    "DEFAULT_CLI_CLIENT_ID_ENV",
    "DEFAULT_CREDENTIALS_PATH",
]
