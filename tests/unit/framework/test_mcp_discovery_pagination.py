"""Discovery must publish a complete catalog or fail without returning a partial one."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
from mcp.types import ListToolsResult, PaginatedRequestParams, Tool
import pytest

from framework.mcp import client as client_module
from framework.mcp.client import McpClientError, McpRequestTimeoutError, StreamableHttpMcpClient


@pytest.fixture
def sdk_session(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.initialize.return_value = SimpleNamespace(
        serverInfo=SimpleNamespace(name="paged-server", version="1.0"), protocolVersion="2025-11-25"
    )

    @asynccontextmanager
    async def transport(*_args, **_kwargs):
        yield None, None, None

    monkeypatch.setattr(client_module, "streamable_http_client", transport)
    monkeypatch.setattr(client_module, "_CatalogSession", lambda *_args, **_kwargs: session)
    monkeypatch.setattr(
        client_module, "assert_url_fetch_allowed", AsyncMock(return_value="https://mcp.example.com/mcp")
    )
    return session


def page(*names: str, cursor: str | None = None) -> ListToolsResult:
    return ListToolsResult(tools=[Tool(name=name, inputSchema={"type": "object"}) for name in names], nextCursor=cursor)


async def test_discovery_collects_all_pages_including_empty_intermediate_page(sdk_session: AsyncMock) -> None:
    sdk_session.list_tools.side_effect = [page("zeta", cursor="page-two"), page(cursor=""), page("alpha")]
    result = await StreamableHttpMcpClient().discover("https://mcp.example.com/mcp")
    assert [tool.remote_tool_name for tool in result.tools] == ["alpha", "zeta"]
    assert sdk_session.list_tools.await_args_list == [
        call(),
        call(params=PaginatedRequestParams(cursor="page-two")),
        call(params=PaginatedRequestParams(cursor="")),
    ]


async def test_discovery_rejects_later_page_failure(
    sdk_session: AsyncMock,
) -> None:
    sdk_session.list_tools.side_effect = [page("alpha", cursor="page-two"), RuntimeError("second page unavailable")]
    with pytest.raises(McpClientError, match="MCP discovery failed.*second page unavailable"):
        await StreamableHttpMcpClient().discover("https://mcp.example.com/mcp")


async def test_discovery_rejects_repeated_cursor_instead_of_looping(sdk_session: AsyncMock) -> None:
    sdk_session.list_tools.side_effect = [page("alpha", cursor="repeat"), page("beta", cursor="repeat")]
    with pytest.raises(McpClientError, match="repeated pagination cursor"):
        await StreamableHttpMcpClient().discover("https://mcp.example.com/mcp")
    assert sdk_session.list_tools.await_count == 2


async def test_discovery_validates_tools_from_later_pages(sdk_session: AsyncMock) -> None:
    sdk_session.list_tools.side_effect = [
        page("alpha", cursor="page-two"),
        ListToolsResult(tools=[Tool(name="invalid_later", inputSchema={"type": "array"})]),
    ]
    with pytest.raises(McpClientError, match="invalid_later.*inputSchema.type must be 'object'"):
        await StreamableHttpMcpClient().discover("https://mcp.example.com/mcp")


async def test_discovery_deadline_bounds_unique_empty_pages_and_closes_resources(
    sdk_session: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    deadline = asyncio.timeout(None)
    configured_budgets: list[float] = []
    page_count = 0
    transport_closed = False
    http_client = httpx.AsyncClient()

    def controlled_deadline(seconds: float):
        configured_budgets.append(seconds)
        return deadline

    @asynccontextmanager
    async def transport(*_args, **_kwargs):
        nonlocal transport_closed
        try:
            yield None, None, None
        finally:
            transport_closed = True

    async def next_unique_page(**_kwargs):
        nonlocal page_count
        page_count += 1
        if page_count == 3:
            # Expire the real deadline at a deterministic await boundary rather
            # than depending on wall-clock speed under concurrent CI load.
            deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.sleep(0)
        return page(cursor=f"unique-{page_count}")

    sdk_session.list_tools.side_effect = next_unique_page
    monkeypatch.setattr(
        client_module,
        "asyncio",
        SimpleNamespace(timeout=controlled_deadline, Event=asyncio.Event, TaskGroup=asyncio.TaskGroup),
    )
    monkeypatch.setattr(client_module, "streamable_http_client", transport)
    monkeypatch.setattr(client_module, "_create_mcp_http_client", lambda **_kwargs: http_client)

    with pytest.raises(McpRequestTimeoutError, match="^MCP server request timed out$"):
        await StreamableHttpMcpClient(read_timeout_seconds=17.0).discover("https://mcp.example.com/mcp")

    assert configured_budgets == [17.0]
    assert page_count == 3
    assert transport_closed is True
    assert http_client.is_closed is True
    sdk_session.__aexit__.assert_awaited_once()
