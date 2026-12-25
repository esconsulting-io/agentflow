"""A connection provider for tests: a registered manifest and a fake provider HTTP boundary.

Only the provider's HTTP endpoints are faked (``httpx.MockTransport``). Connection storage, encryption, the
OAuth broker and the tool runtime run for real against the session's PostgreSQL database.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import parse_qs
import uuid

import httpx
from pydantic import SecretStr
import pytest

from agentflow_core.config.settings import settings
from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.integrations.manifests import register_connection_provider
from agentflow_core.provider_catalog.connections import (
    ConnectionAccountIdentity,
    ConnectionCapability,
    ConnectionProviderSpec,
    ConnectionRateLimitPolicy,
    OAuthProviderClient,
)
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS, IntegrationManifest

AUTH_HOST = "https://auth.connections.example.com"
API_BASE = "https://api.connections.example.com/v1"
CALLBACK_URL = "https://agentflow.connections.example.com/api/v1/connections/oauth/callback"
COMPLETION_URL = "https://app.connections.example.com/connections/complete"
CLIENT_ID = "connections-test-client"
CLIENT_SECRET = "connections-test-client-secret"


def provider_manifest(provider_id: str, *, api_base_urls: tuple[str, ...] = (API_BASE,)) -> IntegrationManifest:
    return IntegrationManifest(
        provider_id=provider_id,
        display_name="Acme Docs",
        category="documents",
        description="Acme document search.",
        summary="find and read documents",
        topic="documents",
        keywords=("documents", "files"),
        service=provider_id,
        capability_labels=("Read documents", "Read document metadata"),
        auth_scheme="oauth_authorization_code",
        fields=(),
        docs_url=None,
        probe=None,
        capabilities=("docs.read", "docs.metadata"),
        credential_mode="connection",
        connection=ConnectionProviderSpec(
            icon="document_text",
            auth_methods=("oauth2_authorization_code",),
            ownership=("user",),
            api_base_urls=api_base_urls,
            capabilities=(
                ConnectionCapability(name="docs.read", scopes=("docs:read",), operation="read"),
                ConnectionCapability(name="docs.metadata", scopes=("docs:meta",), operation="read"),
            ),
            oauth=OAuthProviderClient(
                issuer=AUTH_HOST,
                authorization_endpoint=f"{AUTH_HOST}/authorize",
                token_endpoint=f"{AUTH_HOST}/token",
                revocation_endpoint=f"{AUTH_HOST}/revoke",
                client_id_env="ACME_DOCS_TEST_CLIENT_ID",
                client_secret_env="ACME_DOCS_TEST_CLIENT_SECRET",
                token_endpoint_auth_method="client_secret_basic",
                access_model="oauth_scopes",
                token_request_format="form",
                reauth_error_codes=(),
                base_scopes=("profile",),
                authorization_params=(("access_type", "offline"),),
            ),
            account_identity=ConnectionAccountIdentity(
                url=f"{api_base_urls[0]}/me", id_field="account.id", label_field="account.email"
            ),
            request_headers=(("X-Acme-Version", "2026-01-01"),),
            rate_limit=ConnectionRateLimitPolicy(
                max_retries=2, max_wait_seconds=5.0, quota_remaining_header=None, quota_reset_header=None
            ),
            public_settings=(),
        ),
    )


@dataclass
class FakeProvider:
    """Token, identity, revocation and API endpoints of one OAuth provider, recording every request."""

    account_id: str = "acct-1"
    account_email: str = "member@example.com"
    granted_scope: str | None = None
    access_lifetime: int = 3600
    rotate_refresh_tokens: bool = True
    reject_refresh: str | None = None
    exchanged_codes: list[str] = field(default_factory=list)
    exchanged_code_verifiers: dict[str, str] = field(default_factory=dict)
    refresh_requests: list[str] = field(default_factory=list)
    revoked: list[tuple[str, str]] = field(default_factory=list)
    api_requests: list[httpx.Request] = field(default_factory=list)
    valid_access_tokens: set[str] = field(default_factory=set)
    valid_refresh_tokens: set[str] = field(default_factory=set)

    def _issue(self, *, refresh_token: str | None) -> dict[str, object]:
        access = f"access-{uuid.uuid4().hex}"
        self.valid_access_tokens.add(access)
        body: dict[str, object] = {"access_token": access, "token_type": "Bearer", "expires_in": self.access_lifetime}
        if refresh_token is not None:
            self.valid_refresh_tokens.add(refresh_token)
            body["refresh_token"] = refresh_token
        if self.granted_scope is not None:
            body["scope"] = self.granted_scope
        return body

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{AUTH_HOST}/token":
            assert request.headers["Authorization"].startswith("Basic ")
            form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
            if form["grant_type"] == "authorization_code":
                assert form["code_verifier"]
                assert form["redirect_uri"] == CALLBACK_URL
                self.exchanged_codes.append(form["code"])
                self.exchanged_code_verifiers[form["code"]] = form["code_verifier"]
                return httpx.Response(200, json=self._issue(refresh_token=f"refresh-{uuid.uuid4().hex}"))
            assert form["grant_type"] == "refresh_token"
            presented = form["refresh_token"]
            self.refresh_requests.append(presented)
            if self.reject_refresh is not None:
                return httpx.Response(400, json={"error": self.reject_refresh})
            if presented not in self.valid_refresh_tokens:
                return httpx.Response(400, json={"error": "invalid_grant"})
            rotated = None
            if self.rotate_refresh_tokens:
                self.valid_refresh_tokens.discard(presented)
                rotated = f"refresh-{uuid.uuid4().hex}"
            body = self._issue(refresh_token=rotated)
            return httpx.Response(200, json=body)
        if url == f"{AUTH_HOST}/revoke":
            form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
            self.revoked.append((form["token"], form["token_type_hint"]))
            self.valid_refresh_tokens.discard(form["token"])
            return httpx.Response(200)
        self.api_requests.append(request)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token not in self.valid_access_tokens:
            return httpx.Response(401, json={"error": "invalid_token"})
        if url.endswith("/me"):
            return httpx.Response(200, json={"account": {"id": self.account_id, "email": self.account_email}})
        if url.endswith("/redirect"):
            return httpx.Response(302, headers={"Location": "https://elsewhere.example.com/steal"})
        return httpx.Response(200, json={"path": request.url.path})


@pytest.fixture
def connection_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ENCRYPTION_KEY", "1" * 64)
    monkeypatch.setenv("ACME_DOCS_TEST_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("ACME_DOCS_TEST_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setattr(
        settings, "CONNECTIONS_OAUTH_STATE_SIGNING_SECRET", SecretStr("connections-state-signing-secret")
    )
    monkeypatch.setattr(settings, "CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL", CALLBACK_URL)
    monkeypatch.setattr(settings, "CONNECTIONS_OAUTH_COMPLETION_ORIGINS", "https://app.connections.example.com")
    get_key_provider.cache_clear()
    yield
    get_key_provider.cache_clear()


@pytest.fixture
def connection_provider(connection_environment: None) -> Iterator[IntegrationManifest]:
    del connection_environment
    manifest = provider_manifest(f"acme_docs_{uuid.uuid4().hex[:8]}")
    register_connection_provider(manifest)
    try:
        yield manifest
    finally:
        CONNECTION_PROVIDERS.pop(manifest.provider_id, None)


@pytest.fixture
def fake_provider(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    provider = FakeProvider()
    transport = httpx.MockTransport(provider.handle)
    monkeypatch.setattr(
        "agentflow_core.connections.oauth_broker.oauth_http_client",
        lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
    )
    monkeypatch.setattr("agentflow_core.connections.runtime.connection_http_transport", lambda: transport)
    return provider


__all__ = [
    "API_BASE",
    "AUTH_HOST",
    "CALLBACK_URL",
    "CLIENT_ID",
    "COMPLETION_URL",
    "FakeProvider",
    "connection_environment",
    "connection_provider",
    "fake_provider",
    "provider_manifest",
]
