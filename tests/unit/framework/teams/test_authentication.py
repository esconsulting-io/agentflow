"""Only Microsoft-signed activities for this bot and connector can enqueue work."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
import pytest

from agentflow_core.teams import client
from agentflow_core.teams.client import bot_framework_jwks, require_connector_url, validate_activity_token


async def test_microsoft_signature_bot_audience_and_connector_are_all_required(monkeypatch):
    app_id = uuid4()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    async def _signing_key(_token):
        return SimpleNamespace(key=key.public_key())

    monkeypatch.setattr(bot_framework_jwks, "signing_key", _signing_key)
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


def test_token_validation_uses_the_teams_sdk_values_for_the_public_cloud():
    """``agentflow_core/teams/client.py`` restates them so that a process can import it without the SDK."""
    from microsoft_teams.api.auth.cloud_environment import PUBLIC
    from microsoft_teams.apps.auth import token_validator

    assert PUBLIC.token_issuer == client.BOT_FRAMEWORK_ISSUER
    assert PUBLIC.openid_metadata_url.removesuffix("openidconfiguration") + "keys" == client.BOT_FRAMEWORK_KEYS_URL
    assert client.JWT_LEEWAY_SECONDS == token_validator.JWT_LEEWAY_SECONDS
