"""Only Microsoft-signed activities for this bot and connector can enqueue work."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
import pytest

from framework.teams.client import activity_validator, require_connector_url, validate_activity_token


async def test_microsoft_signature_bot_audience_and_connector_are_all_required(monkeypatch):
    app_id = uuid4()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    validator = activity_validator(app_id)
    monkeypatch.setattr(
        validator._service_validator._jwks_client,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key=key.public_key()),
    )
    service_url = "https://smba.trafficmanager.net/amer/"
    claims = {
        "iss": "https://api.botframework.com",
        "aud": str(app_id),
        "serviceurl": service_url,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }
    token = jwt.encode(claims, key, algorithm="RS256")
    await validate_activity_token(app_id, token, service_url)
    for override in (
        {"aud": str(uuid4())},
        {"serviceurl": "https://smba.trafficmanager.net/other/"},
        {"iss": "https://untrusted.invalid"},
    ):
        with pytest.raises(jwt.InvalidTokenError):
            await validate_activity_token(app_id, jwt.encode(claims | override, key, algorithm="RS256"), service_url)
    attacker = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(jwt.InvalidSignatureError):
        await validate_activity_token(app_id, jwt.encode(claims, attacker, algorithm="RS256"), service_url)


@pytest.mark.parametrize(
    "url",
    [
        "http://smba.trafficmanager.net/amer/",
        "https://smba.trafficmanager.net.attacker.invalid/",
        "https://user:password@smba.trafficmanager.net/",
        "https://127.0.0.1/",
        "https://smba.trafficmanager.net/?secret=1",
    ],
)
def test_connector_never_receives_credentials_at_unapproved_destinations(url):
    with pytest.raises(ValueError, match="Unsupported Teams connector"):
        require_connector_url(url)


@pytest.mark.parametrize(
    "subject,verified,status",
    [
        ("auth0|teams-user", True, None),
        ("auth0|someone-else", True, 409),
        ("auth0|teams-user", False, 409),
    ],
)
async def test_access_token_email_is_resolved_only_from_the_matching_verified_profile(
    monkeypatch, subject, verified, status
):
    import httpx

    from framework.domain_errors import DomainOperationError
    from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
    from framework.teams.identity import current_user_email

    identity = PrincipalRef(
        provider="auth0", issuer="https://identity.example.test/", subject="auth0|teams-user", kind="human"
    )
    principal = AuthenticatedPrincipal(identity=identity, credential_identity=identity, tenant_name="test")
    requests = []

    def provider(request):
        requests.append(request)
        return httpx.Response(200, json={"sub": subject, "email_verified": verified, "email": "member@example.test"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "framework.teams.identity.httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(provider)),
            HTTPError=httpx.HTTPError,
        ),
    )
    if status is None:
        assert await current_user_email(principal, "disposable-test-bearer") == "member@example.test"
    else:
        with pytest.raises(DomainOperationError) as error:
            await current_user_email(principal, "disposable-test-bearer")
        assert error.value.reason == "conflict"
    assert [str(request.url) for request in requests] == ["https://identity.example.test/userinfo"]
    assert requests[0].headers["Authorization"] == "Bearer disposable-test-bearer"
