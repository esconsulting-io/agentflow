"""Microsoft authenticated activity validation and bounded connector calls."""

from __future__ import annotations

import asyncio
from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
import jwt

from framework.database.migration_models import TeamsBot
from framework.utils.encryption import get_encryption_service

if TYPE_CHECKING:
    from microsoft_teams.apps.auth.token_validator import InboundActivityTokenValidator


@lru_cache(maxsize=128)
def activity_validator(client_id: UUID) -> InboundActivityTokenValidator:
    from microsoft_teams.apps.auth.token_validator import InboundActivityTokenValidator

    return InboundActivityTokenValidator(str(client_id))


async def validate_activity_token(client_id: UUID, bearer: str, service_url: str) -> None:
    unverified = jwt.decode(bearer, options={"verify_signature": False}, algorithms=["RS256"])
    if unverified.get("iss") != "https://api.botframework.com" or "exp" not in unverified:
        raise jwt.InvalidTokenError("Unsupported Microsoft activity issuer")
    validator = activity_validator(client_id)
    # The SDK uses synchronous PyJWKClient network I/O when its signing key cache is cold.
    await asyncio.to_thread(lambda: asyncio.run(validator.validate_token(bearer, service_url=service_url)))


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
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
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
