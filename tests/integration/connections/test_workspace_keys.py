"""Workspace API keys: stored keys, platform-key references, the ``owner="workspace"`` tool contract, and the
Integrations API that manages them, over the real connection store."""

from __future__ import annotations

from collections.abc import Iterator
import json
from typing import Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.endpoints import integrations
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.connections.key_provider import get_key_provider
from framework.connections.requirements import Connection
from framework.connections.workspace_keys import (
    WorkspaceApiKeyUnavailable,
    list_integration_statuses,
    resolve_external_api_key,
    resolve_tenant_workspace_api_key,
)
from framework.context.tool_context import clear_context
from framework.database.connection import get_database, set_current_tenant
from framework.decorators.exceptions import InvalidDefinitionError
from framework.decorators.tool import tool
from framework.integrations.probes import ProbeResult
from framework.models.executable import EventType
from framework.tools.registry import tool_registry
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from tests.fixtures.prerequisites import session_tenant
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.workspace_keys import converge_platform_keys, delete_workspace_key, store_workspace_key

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

_ADMIN = canonical_test_user_id("workspace-keys-admin")


@pytest.fixture(autouse=True)
def _workspace(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ENCRYPTION_KEY", "7" * 64)
    for env_var in ("NEWSAPI_API_KEY", "PERPLEXITY_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)
    get_key_provider.cache_clear()
    set_current_tenant(session_tenant())
    try:
        yield
    finally:
        clear_context()
        set_current_tenant(None)
        get_key_provider.cache_clear()


@pytest.fixture
async def clean_keys() -> Any:
    async def remove() -> None:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                sa.text(
                    "DELETE FROM connections WHERE owner_kind = 'workspace' "
                    "AND provider_id IN ('newsapi', 'perplexity', 'youtube')"
                )
            )
            await session.commit()

    await remove()
    yield
    await remove()


@pytest.fixture
def registered_tools() -> Iterator[list[str]]:
    names: list[str] = []
    yield names
    for name in names:
        registered = tool_registry._tools_by_name.pop(name, None)
        if registered is not None:
            tool_registry._tools_by_id.pop(registered.id, None)


async def _resolve(provider_id: str) -> tuple[str, dict[str, str]]:
    key = await resolve_tenant_workspace_api_key(session_tenant(), provider_id=provider_id)
    return key.source, dict(key.fields)


@pytest.mark.asyncio
async def test_a_saved_key_outranks_the_platform_key_until_it_is_deleted(
    clean_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a saved workspace key does not become the default over the platform key, when deleting it does
    not hand the provider back to the platform key, when the platform reference outlives the deployment's key, or
    when a listing reports a source, hint or configuration other than the store's default."""
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-perplexity")
    await converge_platform_keys(session_tenant())
    assert await _resolve("perplexity") == ("platform", {"api_key": "platform-perplexity"})

    await store_workspace_key(session_tenant(), "perplexity", {"api_key": "  workspace-perplexity-4321 "})
    assert await _resolve("perplexity") == ("tenant", {"api_key": "workspace-perplexity-4321"})
    async with (await get_database()).async_session_factory() as session:
        status = {item.integration_id: item for item in await list_integration_statuses(session)}["perplexity"]
    assert (status.configured, status.source, status.status, status.fields[0].last_four) == (
        True,
        "tenant",
        "configured",
        "4321",
    )
    assert status.fields[0].platform_configured is True

    await delete_workspace_key(session_tenant(), "perplexity")
    assert await _resolve("perplexity") == ("platform", {"api_key": "platform-perplexity"})

    assert await resolve_external_api_key("perplexity", tenant_id=session_tenant()) == "platform-perplexity"

    monkeypatch.delenv("PERPLEXITY_API_KEY")
    await converge_platform_keys(session_tenant())
    with pytest.raises(WorkspaceApiKeyUnavailable) as unavailable:
        await _resolve("perplexity")
    assert unavailable.value.reason == "not_configured"
    assert await resolve_external_api_key("perplexity", tenant_id=session_tenant()) is None


@pytest.mark.asyncio
async def test_a_disabled_platform_key_stays_disabled_through_withdrawal_and_reoffer(
    clean_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when convergence deletes or re-enables a platform connection an admin turned off."""
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-perplexity")
    await converge_platform_keys(session_tenant())
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE connections SET status = 'disabled' WHERE owner_kind = 'workspace' "
                "AND provider_id = 'perplexity' AND credential_source = 'platform'"
            )
        )
        await session.commit()

    async def platform_rows() -> list[tuple[str, bool]]:
        async with (await get_database()).async_session_factory() as session:
            rows = await session.execute(
                sa.text(
                    "SELECT status, is_default FROM connections WHERE owner_kind = 'workspace' "
                    "AND provider_id = 'perplexity' AND credential_source = 'platform'"
                )
            )
        return [(row.status, row.is_default) for row in rows]

    monkeypatch.delenv("PERPLEXITY_API_KEY")
    await converge_platform_keys(session_tenant())
    assert await platform_rows() == [("disabled", True)]
    monkeypatch.setenv("PERPLEXITY_API_KEY", "platform-perplexity")
    await converge_platform_keys(session_tenant())
    assert await platform_rows() == [("disabled", True)]
    with pytest.raises(WorkspaceApiKeyUnavailable) as unavailable:
        await _resolve("perplexity")
    assert unavailable.value.reason == "disabled"


@pytest.mark.asyncio
async def test_a_key_missing_a_required_field_is_rejected_before_it_is_stored(clean_keys: None) -> None:
    """Fails when an incomplete multi-field key, an unknown field or a non-key integration is stored."""
    for provider_id, fields, message in (
        ("reddit", {"client_id": "only-the-id"}, "requires non-empty value"),
        ("perplexity", {"api_key": "k", "extra": "x"}, "has no field"),
        ("slack_agent", {"api_key": "k"}, "is not an API-key integration"),
    ):
        with pytest.raises(ValueError, match=message):
            await store_workspace_key(session_tenant(), provider_id, fields)
    async with (await get_database()).async_session_factory() as session:
        stored = await session.execute(
            sa.text("SELECT count(*) FROM connections WHERE owner_kind = 'workspace' AND provider_id = 'reddit'")
        )
    assert stored.scalar_one() == 0


def _newsapi_tool(registered: list[str]) -> Any:
    name = f"workspace_key_news_{uuid.uuid4().hex[:8]}"

    @tool(
        name=name, auth="internal", requires=[Connection("newsapi", capabilities=["company_news"], owner="workspace")]
    )
    async def read_news(topic: str, *, runtime: ToolRuntimeContext) -> dict[str, Any]:
        """Read company news.

        Args:
            topic: What to read about.
        """
        assert runtime.connections is not None
        key = runtime.connections.api_key("newsapi")
        return {"topic": topic, "source": key.source, "key_suffix": key.value("api_key")[-4:]}

    registered.append(name)
    return read_news


async def _run(tool_function: Any, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid.uuid4().hex[:12]}",
        tenant_id=session_tenant(),
        user_id=canonical_test_user_id("news-reader"),
    )
    events = [event async for event in tool_function.get().run(input=json.dumps(arguments), runtime=runtime)]
    errors = [event for event in events if event.type == EventType.ERROR]
    if errors:
        return None, errors[0].content
    [end] = [event for event in events if event.type == EventType.END]
    return end.content["result"], None


@pytest.mark.asyncio
async def test_a_workspace_requirement_binds_the_default_key_or_names_the_integration_to_set_up(
    clean_keys: None, registered_tools: list[str]
) -> None:
    """Fails when a tool runs without its workspace key, when the failure is not a non-retryable configuration error
    naming the integration, when the tool receives a key other than the workspace default, or when the requirement
    stops expressing the tool's catalog integration dependency."""
    news = _newsapi_tool(registered_tools)
    assert [dependency.to_dict() for dependency in news.get().integration_dependencies] == [
        {"provider_id": "newsapi", "required": True, "visibility": "catalog", "capability": "company_news"}
    ]

    result, error = await _run(news, {"topic": "acme"})
    assert result is None and error is not None
    assert (error["error_type"], error["retryable"]) == ("CONFIGURATION_ERROR", False)
    assert error["error_message"] == (
        "No NewsAPI key is configured for this workspace; tell the user an admin can add one in Integrations "
        "settings. Do not retry."
    )
    assert error["error_info"]["details"] == {"integration_id": "newsapi", "integration_display_name": "NewsAPI"}

    await store_workspace_key(session_tenant(), "newsapi", {"api_key": "news-key-8888"})
    result, error = await _run(news, {"topic": "acme"})
    assert error is None
    assert result == {"topic": "acme", "source": "tenant", "key_suffix": "8888"}

    # A key sealed under another encryption key cannot be opened: the call fails as a configuration error.
    get_key_provider.cache_clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENCRYPTION_KEY", "9" * 64)
        result, error = await _run(news, {"topic": "acme"})
    get_key_provider.cache_clear()
    assert result is None and error is not None
    assert (error["error_type"], error["retryable"]) == ("CONFIGURATION_ERROR", False)
    assert error["error_message"] == (
        "This workspace's NewsAPI key cannot be read and must be entered again; tell the user an admin can add one "
        "in Integrations settings. Do not retry."
    )


def test_workspace_requirements_are_validated_when_the_tool_is_defined() -> None:
    """Fails when a workspace requirement names a provider that is not an API-key integration, a capability the
    provider does not declare, a non-selectable capability without a provider, or is declared alongside
    integration_dependencies."""
    with pytest.raises(ValueError, match="API-key integrations"):
        Connection("slack_agent", capabilities=["channels_read"], owner="workspace")
    with pytest.raises(ValueError, match="does not declare capabilities"):
        Connection("youtube", capabilities=["company_news"], owner="workspace")
    with pytest.raises(ValueError, match="selectable capability"):
        Connection(capabilities=["video_search"], owner="workspace")
    with pytest.raises(InvalidDefinitionError, match="must not also declare integration_dependencies"):

        @tool(
            name=f"workspace_key_both_{uuid.uuid4().hex[:8]}",
            auth="internal",
            integration_dependencies=({"provider_id": "youtube", "capability": "video_search"},),
            requires=[Connection("youtube", capabilities=["video_search"], owner="workspace")],
        )
        async def both(query: str, *, runtime: ToolRuntimeContext) -> str:
            """Search.

            Args:
                query: Query.
            """
            return query


async def _admin() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=_ADMIN,
        email="admin@example.com",
        tenant_name=session_tenant(),
        name="Workspace Admin",
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )


@pytest.mark.asyncio
async def test_the_integrations_api_saves_tests_and_deletes_the_workspace_key(
    clean_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the Integrations API stops reading and writing workspace connections: a saved key not listed with
    its hint, a probe that does not receive the saved key or whose result is not recorded on it, or a delete that
    leaves the key in place."""
    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/v1")
    app.dependency_overrides[integrations.get_current_principal] = _admin
    probe_inputs: list[tuple[str, dict[str, str]]] = []

    async def probe(integration_id: str, credentials: dict[str, str]) -> ProbeResult:
        probe_inputs.append((integration_id, credentials))
        return ProbeResult(ok=False, error="Authentication failed (invalid credentials)")

    monkeypatch.setattr(integrations, "run_integration_probe", probe)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _round_trip(client, probe_inputs)


async def _round_trip(client: AsyncClient, probe_inputs: list[tuple[str, dict[str, str]]]) -> None:
    saved = await client.put(
        "/api/v1/integrations/youtube",
        json={"credentials": {"api_key": "yt-saved-key-2468"}},  # pragma: allowlist secret
    )
    assert saved.status_code == 200, saved.text
    assert (saved.json()["configured"], saved.json()["source"], saved.json()["status"]) == (
        True,
        "tenant",
        "configured",
    )
    assert saved.json()["field_status"] == [
        {"id": "api_key", "configured": True, "last_four": "2468", "source": "tenant"}
    ]

    tested = await client.post("/api/v1/integrations/youtube/test")
    assert tested.json() == {"ok": False, "error": "Authentication failed (invalid credentials)"}
    assert probe_inputs == [("youtube", {"api_key": "yt-saved-key-2468"})]  # pragma: allowlist secret
    listed = {item["id"]: item for item in (await client.get("/api/v1/integrations")).json()["integrations"]}["youtube"]
    assert (listed["status"], listed["last_test_error"], listed["configured"]) == (
        "error",
        "Authentication failed (invalid credentials)",
        True,
    )
    assert listed["last_tested_at"] is not None

    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE connections SET secret_ciphertext = 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA' "
                "WHERE owner_kind = 'workspace' AND provider_id = 'youtube'"
            )
        )
        await session.commit()
    unreadable = await client.post("/api/v1/integrations/youtube/test")
    assert unreadable.json() == {
        "ok": False,
        "error": "This workspace's YouTube Data API key cannot be read and must be entered again.",
    }
    assert len(probe_inputs) == 1

    deleted = await client.delete("/api/v1/integrations/youtube")
    assert deleted.json() == {"success": True}
    after = (await client.get("/api/v1/integrations/youtube")).json()
    assert (after["configured"], after["source"], after["status"]) == (False, "none", "unconfigured")
