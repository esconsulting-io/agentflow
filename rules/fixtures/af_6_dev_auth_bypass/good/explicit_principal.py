# path: tests/unit/test_example.py
import os

from agentflow_core.config.settings import settings


async def test_admin_route(api_client, admin_principal):
    client = api_client(principal=admin_principal)
    response = await client.get("/api/v1/agents")
    assert response.status_code == 200


def test_reads_the_flag():
    assert settings.DEV_AUTH_BYPASS is False
    assert os.environ.get("DEV_AUTH_BYPASS") is None


async def test_dev_user_is_admin(dev_auth_bypass, api_client):
    assert settings.DEV_AUTH_BYPASS is True
