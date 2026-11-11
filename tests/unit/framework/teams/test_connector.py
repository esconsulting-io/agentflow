"""Outbound Teams authentication uses the registered Microsoft tenant."""

from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from framework.database.migration_models import TeamsBot
from framework.teams.client import TeamsConnector


@pytest.mark.asyncio
async def test_member_lookup_uses_token_from_registered_tenant(monkeypatch):
    tenant_id = uuid4()
    bot = TeamsBot(microsoft_tenant_id=tenant_id, client_id=uuid4(), encrypted_client_secret="encrypted")
    connector_url = "https://smba.trafficmanager.net/amer"
    member_url = f"{connector_url}/v3/conversations/channel/members/sender"
    member = {"aadObjectId": str(uuid4())}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            if str(request.url) == f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token":
                return httpx.Response(200, json={"access_token": "tenant-token"})
            return httpx.Response(200, json={"access_token": "shared-token"})
        assert str(request.url) == member_url
        if request.headers.get("Authorization") != "Bearer tenant-token":
            return httpx.Response(401)
        return httpx.Response(200, json=member)

    client_class = httpx.AsyncClient

    def create_client(**kwargs):
        return client_class(transport=httpx.MockTransport(respond), **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("framework.teams.client.httpx.AsyncClient", create_client)
        patch.setattr(
            "framework.teams.client.get_encryption_service",
            Mock(
                return_value=Mock(
                    decrypt=Mock(return_value="test-secret"),
                )
            ),
        )

        assert await TeamsConnector(bot, connector_url).member("channel", "sender") == member
