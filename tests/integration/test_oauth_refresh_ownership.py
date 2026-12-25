import asyncio

from aiohttp import web
import pytest

from agentflow_core.mcp import token_refresh
from agentflow_core.mcp.service import McpService
from tests.fixtures.oauth_refresh_ownership import credential_endpoint, observe_refresh_transaction_ownership

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.mark.protected_behavior("security-0061")
async def test_refresh_transaction_keeps_rotation_owned_through_commit(processing_tenant, monkeypatch, tmp_path):
    observed = await observe_refresh_transaction_ownership(
        monkeypatch, token_refresh.refresh_oauth_credential, tmp_path
    )
    assert observed.dispatches == 1, (
        "Concurrent refresh reused the rotating refresh token before the first transaction committed"
    )
    assert observed.waiter_blocked and observed.protected_during_persistence
    assert observed.status == "active" and observed.fresh_token
    assert not observed.second_rejected


@pytest.mark.protected_behavior("security-0062")
@pytest.mark.parametrize(
    ("http_status", "error", "expected_exception", "expected_status"),
    [
        (400, "invalid_grant", token_refresh.McpReauthRequiredError, "needs_reauth"),
        (500, "server_error", token_refresh.McpTokenRefreshError, "active"),
    ],
)
async def test_owned_refresh_transaction_persists_only_terminal_rejection(
    processing_tenant, monkeypatch, tmp_path, http_status, error, expected_exception, expected_status
):
    async def reject(_request):
        return web.json_response({"error": error}, status=http_status)

    async with credential_endpoint(monkeypatch, reject, tmp_path) as (server, credential):
        with pytest.raises(expected_exception):
            await token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="failure-probe")
        stored = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope="user", user_id="rotation-user"
        )
        assert stored is not None
        assert stored.status == expected_status
        assert stored.plaintext_payload()["tokens"]["access_token"] == "old-access"


@pytest.mark.protected_behavior("security-0063")
@pytest.mark.parametrize("accepted", [True, False])
async def test_refresh_cannot_replace_or_disable_a_reconnected_grant(
    processing_tenant, monkeypatch, tmp_path, accepted
):
    entered, release = asyncio.Event(), asyncio.Event()

    async def exchange(_request):
        entered.set()
        await release.wait()
        if accepted:
            return web.json_response({"access_token": "stale-result", "token_type": "Bearer", "expires_in": 3600})
        return web.json_response({"error": "invalid_grant"}, status=400)

    async with credential_endpoint(monkeypatch, exchange, tmp_path) as (server, credential), asyncio.timeout(10):
        task = asyncio.create_task(
            token_refresh.refresh_oauth_credential(server=server, credential=credential, reason="reconnect-probe")
        )
        try:
            await entered.wait()
            replacement = credential.plaintext_payload()
            replacement["tokens"]["access_token"] = "reconnected-access"
            replacement["tokens"]["refresh_token"] = "reconnected-refresh"
            reconnected = await McpService.upsert_credential(
                server_id=server.id,
                credential_scope="user",
                user_id="rotation-user",
                auth_type="oauth",
                payload=replacement,
                refreshable=True,
            )
            assert reconnected.oauth_grant_id != credential.oauth_grant_id
            release.set()
            with pytest.raises(token_refresh.McpTokenRefreshError, match="changed while"):
                await task
            stored = await McpService.get_runtime_credential(
                server_id=server.id, credential_scope="user", user_id="rotation-user"
            )
            assert stored is not None
            assert stored.oauth_grant_id == reconnected.oauth_grant_id
            assert stored.status == "active"
            assert stored.plaintext_payload()["tokens"]["access_token"] == "reconnected-access"
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
