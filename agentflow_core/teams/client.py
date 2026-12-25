"""Microsoft authenticated activity validation and bounded connector calls."""

from __future__ import annotations

from urllib.parse import quote, urlsplit
from uuid import UUID

import jwt

from agentflow_core.database.migration_models import TeamsBot
from agentflow_core.llm.http_client import fetch_jwks
from agentflow_core.security.jwks import AsyncJwksCache
from agentflow_core.utils.encryption import get_encryption_service
from agentflow_core.utils.http_client import create_http_client

# The Teams SDK's values for Microsoft's public cloud, not imported from it: the SDK takes over a second to import,
# and every process that can run a Teams job would pay that.
BOT_FRAMEWORK_ISSUER = "https://api.botframework.com"
BOT_FRAMEWORK_KEYS_URL = "https://login.botframework.com/v1/.well-known/keys"
JWT_LEEWAY_SECONDS = 300
# The Bot Framework signing keys, fetched on the event loop (the SDK validator uses blocking PyJWKClient I/O).
# Cache contract: see AsyncJwksCache; one per process, keyed by kid; bot_framework_jwks.clear() resets it in tests.
bot_framework_jwks = AsyncJwksCache(BOT_FRAMEWORK_KEYS_URL, fetch=fetch_jwks)


async def validate_activity_token(client_id: UUID, bearer: str, service_url: str) -> None:
    """Accept only a Bot Framework token signed by Microsoft for this bot and this connector.

    Same checks as the Teams SDK's service-token validator (issuer, audience, signature, expiry, serviceurl claim),
    with the signing key from the async JWKS cache so validation never leaves the event loop.
    """
    unverified = jwt.decode(bearer, options={"verify_signature": False}, algorithms=["RS256"])
    if unverified.get("iss") != BOT_FRAMEWORK_ISSUER or "exp" not in unverified:
        raise jwt.InvalidTokenError("Unsupported Microsoft activity issuer")
    signing_key = await bot_framework_jwks.signing_key(bearer)
    app_id = str(client_id)
    payload = jwt.decode(
        bearer,
        signing_key.key,
        algorithms=["RS256"],
        audience=[app_id, f"api://{app_id}", f"api://botid-{app_id}"],
        issuer=[BOT_FRAMEWORK_ISSUER],
        options={"require": ["exp"]},
        leeway=JWT_LEEWAY_SECONDS,
    )
    token_service_url = payload.get("serviceurl")
    if not isinstance(token_service_url, str) or token_service_url.rstrip("/") != service_url.rstrip("/"):
        raise jwt.InvalidTokenError("Teams activity token serviceurl does not match the activity")


def require_connector_url(service_url: str) -> str:
    parsed = urlsplit(service_url)
    hostname = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
        or not (hostname.endswith(".trafficmanager.net") or hostname.endswith(".botframework.com"))
    ):
        raise ValueError("Unsupported Teams connector service URL")
    return service_url.rstrip("/")


class TeamsConnector:
    def __init__(self, bot: TeamsBot, service_url: str):
        self.bot = bot
        self.base_url = require_connector_url(service_url)

    async def _request(self, method: str, path: str, *, payload: dict | None = None) -> dict:
        secret = get_encryption_service().decrypt(self.bot.encrypted_client_secret)
        async with create_http_client(timeout=15, follow_redirects=False) as client:
            token_response = await client.post(
                f"https://login.microsoftonline.com/{self.bot.microsoft_tenant_id}/oauth2/v2.0/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": str(self.bot.client_id),
                    "client_secret": secret,
                    "scope": "https://api.botframework.com/.default",
                },
            )
            token_response.raise_for_status()
            token = token_response.json()["access_token"]
            response = await client.request(
                method, f"{self.base_url}{path}", json=payload, headers={"Authorization": f"Bearer {token}"}
            )
            response.raise_for_status()
            return response.json()

    async def member(self, conversation_id: str, user_id: str) -> dict:
        return await self._request(
            "GET", f"/v3/conversations/{quote(conversation_id, safe='')}/members/{quote(user_id, safe='')}"
        )

    async def send(self, conversation_id: str, root_message_id: str, text: str) -> str:
        result = await self._request(
            "POST",
            f"/v3/conversations/{quote(conversation_id, safe='')}/activities",
            payload={"type": "message", "text": text, "textFormat": "markdown", "replyToId": root_message_id},
        )
        return result["id"]
