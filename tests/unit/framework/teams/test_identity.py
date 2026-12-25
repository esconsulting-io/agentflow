"""Teams linking sends the user's bearer only to their own provider's public HTTPS /userinfo endpoint."""

import socket

import httpx
from pydantic import SecretStr
import pytest

from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.identity.principal import DelegatedActor
from agentflow_core.security import url_safety
from agentflow_core.teams import identity
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture

ISSUER = "https://customer.okta.test/oauth2/default"
BEARER = "synthetic-user-bearer"


def _human(issuer: str = ISSUER, provider: str = "okta") -> PrincipalRef:
    return PrincipalRef(provider=provider, issuer=issuer, subject="member-1", kind="human")


def _principal(identity_ref: PrincipalRef | None = None, **kwargs):
    return authenticated_principal_fixture(identity=identity_ref or _human(), tenant_name="teams-tenant", **kwargs)


@pytest.fixture
def userinfo(monkeypatch):
    """Serve /userinfo from a mock transport and record every request that reached it."""
    requests: list[httpx.Request] = []
    profile: dict[str, object] = {"sub": "member-1", "email": "member@customer.test", "email_verified": True}

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=profile)

    monkeypatch.setattr(identity, "public_http_transport", lambda: httpx.MockTransport(handle))
    return requests, profile


async def test_verified_token_email_needs_no_userinfo_call(userinfo):
    requests, _ = userinfo
    principal = _principal(email="member@customer.test", token_claims={"email_verified": True})

    assert await identity.current_user_email(principal, BEARER) == "member@customer.test"
    assert requests == []


@pytest.mark.parametrize(
    ("provider", "issuer"),
    [("okta", ISSUER), ("okta", f"{ISSUER}/"), ("auth0", f"{ISSUER}/")],
)
async def test_any_provider_with_public_https_issuer_uses_its_userinfo(userinfo, provider, issuer):
    requests, _ = userinfo
    principal = _principal(_human(issuer, provider))

    assert await identity.current_user_email(principal, BEARER) == "member@customer.test"
    assert [(str(r.url), r.headers["Authorization"]) for r in requests] == [(f"{ISSUER}/userinfo", f"Bearer {BEARER}")]


@pytest.mark.parametrize(
    "case",
    ["missing_bearer", "delegated", "runtime_session", "http", "query", "loopback_ip", "private_ip", "localhost"],
)
async def test_ineligible_principal_or_unsafe_issuer_fails_closed_without_sending_the_bearer(userinfo, case):
    requests, _ = userinfo
    bearer: str | None = BEARER
    issuers = {
        "http": "http://customer.okta.test",
        "query": "https://customer.okta.test/?tenant=a",
        "loopback_ip": "https://127.0.0.1",
        "private_ip": "https://10.0.0.5",
        "localhost": "https://idp.localhost",
    }
    if case == "missing_bearer":
        principal, bearer = _principal(), None
    elif case == "delegated":
        service = PrincipalRef(provider="okta", issuer=ISSUER, subject="svc|caller", kind="service")
        principal = _principal(credential_identity=service, delegated_actor=DelegatedActor(identity=_human()))
    elif case == "runtime_session":
        principal = _principal(token_use="runtime_session")
    else:
        principal = _principal(_human(issuers[case]))

    with pytest.raises(DomainOperationError) as refused:
        await identity.current_user_email(principal, bearer)

    assert (refused.value.reason, str(refused.value)) == (
        "conflict",
        "Your identity provider must supply a verified email to connect Teams.",
    )
    assert requests == []


@pytest.mark.protected_behavior("static-key-bearer-is-never-sent-to-the-issuer-name")
async def test_a_static_key_users_bearer_is_never_sent_to_the_issuer_name(userinfo, monkeypatch):
    requests, _ = userinfo
    static = {
        "AGENTFLOW_AUTH_STATIC_ISSUER": f"{ISSUER}/",
        "AGENTFLOW_AUTH_STATIC_AUDIENCES": '["agentflow"]',
        "AGENTFLOW_AUTH_STATIC_ALGORITHM": "HS256",
        "AGENTFLOW_AUTH_STATIC_SECRET": SecretStr("static-key-secret-for-tests-only"),
    }
    for name, value in static.items():
        monkeypatch.setattr(identity.settings, name, value)

    with pytest.raises(DomainOperationError, match="must supply a verified email"):
        await identity.current_user_email(_principal(_human(provider="jwt")), BEARER)

    assert requests == []


@pytest.mark.parametrize("change", [{"sub": "someone-else"}, {"email_verified": False}])
async def test_userinfo_without_a_matching_verified_email_fails_closed(userinfo, change):
    requests, profile = userinfo
    profile.update(change)

    with pytest.raises(DomainOperationError) as refused:
        await identity.current_user_email(_principal(), BEARER)

    assert (refused.value.reason, str(refused.value)) == (
        "conflict",
        "Your identity provider did not return a matching verified email.",
    )
    assert len(requests) == 1


async def test_issuer_resolving_to_a_private_address_is_never_contacted(monkeypatch):
    def private_address(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", private_address)

    with pytest.raises(DomainOperationError) as refused:
        await identity.current_user_email(_principal(), BEARER)

    assert refused.value.reason == "unavailable"
    assert isinstance(refused.value.__cause__, httpx.ConnectError)
    assert "non-public address" in str(refused.value.__cause__)
