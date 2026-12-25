"""An OAuth server that keeps announcing tool changes neither locks its users out nor keeps withdrawn access alive."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import uuid

import pytest
from sqlalchemy import event

from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.catalog import agent_tool_assignment_service
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.mcp_tool_access import UNSETTLED_TOOL_ACCESS_SECONDS
from agentflow_core.integrations.mcp_projection_refresh import refresh_projection_candidates
from agentflow_core.mcp import imported_catalog, notifications, service as mcp_service, token_refresh
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.errors import McpClientError
from agentflow_core.mcp.notifications import McpServiceError, invalidate_notified_catalog
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import McpServerRecord
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

POLL_SECONDS = 60
AsyncStep = Callable[[], Awaitable[None]]


def _discovery(digest: str = "a", *, cache_ttl_ms: int | None = None) -> McpDiscoveryResult:
    return McpDiscoveryResult(
        "notifying",
        "1",
        "2025-11-25",
        [DiscoveredMcpTool("read", "Read", None, {"type": "object"}, None, digest * 64)],
        digest * 64,
        cache_ttl_ms=cache_ttl_ms,
        cache_scope=None if cache_ttl_ms is None else "private",
    )


@dataclass
class _Connection:
    """One OAuth server with an imported tool, its remote side, and a clock that only the test moves."""

    tenant: str
    server: McpServerRecord
    now: datetime
    tool_name: str = ""
    during_discovery: dict[str, list[AsyncStep]] = field(default_factory=dict)
    discovery: McpDiscoveryResult = field(default_factory=_discovery)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def tick(self) -> datetime:
        self.now += timedelta(milliseconds=1)
        return self.now

    async def connect(self, user: str, **token: str) -> None:
        credential = await McpService.upsert_credential(
            server_id=self.server.id,
            credential_scope="user",
            user_id=user,
            auth_type="oauth",
            payload={"tokens": {"access_token": user, "token_type": "Bearer", **token}},
        )
        await McpService.replace_user_tool_access(
            server_id=self.server.id,
            user_id=user,
            credential_grant_id=credential.oauth_grant_id,
            discovery=self.discovery,
        )

    async def credential(self, user: str):
        return await McpService.get_runtime_credential(server_id=self.server.id, credential_scope="user", user_id=user)

    async def notify(self, user: str) -> None:
        await invalidate_notified_catalog(
            server_id=self.server.id,
            credential_id=(await self.credential(user)).id,
            endpoint=self.server.endpoint_url,
        )

    async def poll(self) -> int:
        """Refresh what is due for this server, as one pass of the refresh worker does."""
        due = await McpService.list_oauth_projection_refresh_candidates(
            stale_after_seconds=900, limit=100, server_ids=[self.server.id]
        )
        return await refresh_projection_candidates(
            credentials=due, tenant_id=self.tenant, concurrency=1, reason="background_worker"
        )

    async def has_tool(self, user: str) -> bool:
        """Ask both the list a turn is built from and the check before a call; they must agree."""
        tool = tool_runtime_from_data(await ToolService.get_tool_by_name(self.tool_name))
        visible = await McpService.resolve_user_visible_tool_names(tools=[tool], user_id=user)
        grant = (await self.credential(user)).oauth_grant_id
        callable_now = await McpService.user_can_access_tool(tool, user_id=user, credential_grant_id=grant)
        assert (self.tool_name in visible) == callable_now
        return callable_now


@pytest.fixture
async def connection(processing_tenant, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "12" * 32)
    get_encryption_service.cache_clear()
    server = await McpService.create_server(
        name=f"notifying_{uuid.uuid4().hex[:12]}",
        display_name="Notifying server",
        endpoint_url="https://notifying.example.com/mcp",
        auth_type="oauth",
    )
    state = _Connection(processing_tenant, server, utc_now_aware() - timedelta(days=1))
    for module in (mcp_service, notifications, imported_catalog, token_refresh, agent_tool_assignment_service):
        monkeypatch.setattr(module, "utc_now_aware", state.tick)

    async def discover(_endpoint_url, *, headers):
        user = headers["Authorization"].removeprefix("Bearer ")
        steps = state.during_discovery.get(user)
        if steps:
            await steps.pop(0)()
        return state.discovery

    monkeypatch.setattr(McpService._client, "discover", discover)
    try:
        await McpService.update_server_catalog(server.id, discovery=_discovery(), expected_server=server)
        imported = await McpService.import_tool(
            server_id=server.id, remote_tool_name="read", created_by_user_id=_user("admin"), available=True
        )
        state.tool_name = imported.name
        state.server = await McpService.get_server(server.id)
        yield state
    finally:
        await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()


async def _assign_to(agent_id: str, connection: _Connection) -> None:
    db = await get_database()
    import_tool_modules()
    await create_tenant_tool_state().sync_system_tools_to_db(db)
    tool = await ToolService.get_tool_by_name(connection.tool_name)
    await AgentCatalogStore(db).assign_tool_to_agent(agent_id, tool.id)


def _user(name: str) -> str:
    return canonical_test_user_id(f"notifying-{name}")


async def _unsettled(connection: _Connection, user: str, **token: str) -> None:
    """Leave ``user`` with tools from a refresh that answered one notification and was overtaken by another."""
    await connection.connect(user, **token)
    await connection.notify(user)
    assert not await connection.has_tool(user)
    connection.during_discovery[user] = [lambda: connection.notify(user)]
    assert await connection.poll() == 1
    assert await connection.has_tool(user)


@pytest.mark.parametrize("cache_ttl_ms", [None, 3_600_000], ids=["no-hint", "hour-long-hint"])
async def test_a_notification_during_every_refresh_does_not_lock_the_user_out(connection, cache_ttl_ms):
    user = _user("owner")
    connection.discovery = _discovery(cache_ttl_ms=cache_ttl_ms)
    await connection.connect(user)
    await connection.notify(user)
    assert not await connection.has_tool(user)

    connection.during_discovery[user] = [lambda: connection.notify(user)] * 4
    for _ in range(4):
        assert await connection.poll() == 1
        assert await connection.has_tool(user)
        connection.advance(POLL_SECONDS)
        assert await connection.has_tool(user)

    # The notification of the fourth refresh is still owed one. Undisturbed, it settles the list.
    assert await connection.poll() == 1
    connection.advance(UNSETTLED_TOOL_ACCESS_SECONDS + 1)
    assert await connection.has_tool(user)
    assert await connection.poll() == 0


@pytest.mark.parametrize("follow_up", ["nobody-polls", "fails", "keeps-notifying"])
async def test_unsettled_tools_are_suspended_at_the_limit(connection, follow_up):
    user = _user("owner")

    async def fail():
        raise McpClientError("fixture outage", status_code=503)

    await _unsettled(connection, user)
    stored_at = (await connection.credential(user)).tool_projection_refreshed_at
    for _ in range(3):
        connection.advance(UNSETTLED_TOOL_ACCESS_SECONDS / 4)
        if follow_up == "fails":
            connection.during_discovery[user] = [fail]
            assert await connection.poll() == 0
        elif follow_up == "keeps-notifying":
            await connection.notify(user)
        assert await connection.has_tool(user)
    connection.now = stored_at + timedelta(seconds=UNSETTLED_TOOL_ACCESS_SECONDS)
    assert not await connection.has_tool(user)

    # Suspended, not lost: the refresh is still owed and brings the tools back.
    assert await connection.poll() == 1
    assert await connection.has_tool(user)


async def test_an_agent_turn_already_running_loses_unsettled_tools_at_the_limit(connection, owned_agent_runtime):
    """A turn keeps what it read until this generation changes, so the limit must change it without any write."""
    identity = owned_agent_runtime.identity
    db = await get_database()
    await _assign_to(identity.agent_id, connection)
    runtime = build_tool_runtime_context(
        call_id="call",
        root_call_id="root",
        agent_id=identity.agent_id,
        tenant_id=identity.tenant_id,
        user_id=identity.user_id,
    )

    async def generation():
        await agent_tool_assignment_service.get_active_agent_tool_assignments(
            db, [identity.agent_id], mcp_runtime=runtime
        )
        return dict(runtime.mcp_runtime_cache.generations)

    await _unsettled(connection, identity.user_id)
    stored_at = (await connection.credential(identity.user_id)).tool_projection_refreshed_at
    usable = await generation()
    connection.now = stored_at + timedelta(seconds=UNSETTLED_TOOL_ACCESS_SECONDS - 1)
    assert await generation() == usable
    connection.now = stored_at + timedelta(seconds=UNSETTLED_TOOL_ACCESS_SECONDS)
    assert await generation() != usable


async def test_the_first_notification_still_suspends_at_once(connection):
    """Also when it arrives during a routine refresh, which was not answering a notification."""
    user = _user("owner")
    await connection.connect(user)
    connection.advance(901)
    connection.during_discovery[user] = [lambda: connection.notify(user)]
    assert await connection.poll() == 0
    assert not await connection.has_tool(user)

    assert await connection.poll() == 1
    assert await connection.has_tool(user)
    await connection.notify(user)
    assert not await connection.has_tool(user)


@pytest.mark.parametrize("change", ["revoked", "replaced", "deleted"])
@pytest.mark.parametrize("when", ["during-the-refresh", "while-unsettled"])
async def test_a_withdrawn_sign_in_neither_restores_nor_keeps_tools(connection, change, when):
    user = _user("owner")
    tool = tool_runtime_from_data(await ToolService.get_tool_by_name(connection.tool_name))

    async def withdraw():
        credential = await connection.credential(user)
        if change == "revoked":
            assert await McpService.set_oauth_grant_needs_reauth(
                server_id=connection.server.id, credential_id=credential.id, oauth_grant_id=credential.oauth_grant_id
            )
        elif change == "deleted":
            await McpService.delete_credential(server_id=connection.server.id, credential_id=credential.id)
        else:
            await McpService.upsert_credential(
                server_id=connection.server.id,
                credential_scope="user",
                user_id=user,
                auth_type="oauth",
                payload={"tokens": {"access_token": "another-sign-in", "token_type": "Bearer"}},
            )

    async def notify_and_withdraw():
        await connection.notify(user)
        await withdraw()

    await _unsettled(connection, user)
    grant = (await connection.credential(user)).oauth_grant_id
    if when == "during-the-refresh":
        connection.during_discovery[user] = [notify_and_withdraw]
        assert await connection.poll() == 0
    else:
        await withdraw()
    assert await McpService.resolve_user_visible_tool_names(tools=[tool], user_id=user) == set()
    assert not await McpService.user_can_access_tool(tool, user_id=user, credential_grant_id=grant)


async def test_an_expired_token_does_not_keep_unsettled_tools(connection):
    user = _user("owner")
    expires_at = connection.now + timedelta(seconds=UNSETTLED_TOOL_ACCESS_SECONDS - 5)
    await _unsettled(connection, user, expires_at=expires_at.isoformat())
    connection.now = expires_at - timedelta(seconds=1)
    assert await connection.has_tool(user)
    connection.now = expires_at
    assert not await connection.has_tool(user)


async def test_a_token_rotated_during_the_refresh_refuses_its_result(connection):
    user = _user("owner")
    await connection.connect(user)
    await connection.notify(user)

    async def notify_and_rotate():
        await connection.notify(user)
        credential = await connection.credential(user)
        await McpService.update_credential(
            server_id=connection.server.id,
            credential_id=credential.id,
            auth_type="oauth",
            payload={"tokens": {"access_token": user, "token_type": "Bearer"}},
            status="active",
            expected_oauth_grant_id=credential.oauth_grant_id,
        )

    connection.during_discovery[user] = [notify_and_rotate]
    assert await connection.poll() == 0
    assert not await connection.has_tool(user)


async def test_a_server_edited_during_the_refresh_refuses_its_result(connection):
    user = _user("owner")
    await connection.connect(user)
    await connection.notify(user)

    async def notify_and_edit():
        await connection.notify(user)
        await McpService.update_server(connection.server.id, tenant_context_header="X-Tenant")

    connection.during_discovery[user] = [notify_and_edit]
    assert await connection.poll() == 0
    assert not await connection.has_tool(user)


async def test_an_older_refresh_never_replaces_a_newer_one(connection):
    """The older refresh also saw a notification arrive, after the newer refresh had stored its list."""
    user = _user("owner")
    await connection.connect(user)
    await connection.notify(user)
    older = await connection.credential(user)
    assert await connection.poll() == 1
    await connection.notify(user)
    assert not await connection.has_tool(user)

    with pytest.raises(McpServiceError, match="credential changed"):
        await McpService.replace_user_tool_access(
            server_id=connection.server.id,
            user_id=user,
            credential_grant_id=older.oauth_grant_id,
            discovery=_discovery(),
            observed_credential=older,
        )
    assert not await connection.has_tool(user)


async def test_one_users_notifications_and_refreshes_leave_the_other_user_alone(connection):
    first, second = _user("first"), _user("second")
    await connection.connect(second)
    second_before = await connection.credential(second)
    await _unsettled(connection, first)
    assert await connection.credential(second) == second_before
    await connection.notify(second)
    assert not await connection.has_tool(second)
    assert await connection.has_tool(first)

    # Only the first user's refresh works, and it gives the second user nothing.
    async def fail():
        raise McpClientError("fixture outage", status_code=503)

    connection.during_discovery = {first: [lambda: connection.notify(first)], second: [fail]}
    assert await connection.poll() == 1
    assert await connection.has_tool(first)
    assert not await connection.has_tool(second)


async def test_a_changed_tool_still_needs_review_before_an_agent_may_use_it(connection, owned_agent_runtime):
    user = _user("owner")
    await _assign_to(owned_agent_runtime.identity.agent_id, connection)
    await connection.connect(user)
    await connection.notify(user)
    connection.discovery = _discovery("b")
    connection.during_discovery[user] = [lambda: connection.notify(user)]
    assert await connection.poll() == 1
    changed = await ToolService.get_tool_by_name(connection.tool_name)
    assert changed.configuration["mcp"]["catalog_status"] == "needs_review"
    assert (
        await McpService.resolve_user_visible_tool_names(tools=[tool_runtime_from_data(changed)], user_id=user) == set()
    )


async def test_a_poll_reads_its_work_once_however_many_users_are_unsettled(connection):
    """Each refresh writes its own user's list; finding the work and the servers does not grow with the users."""
    statements: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(" ".join(statement.split()))

    db = await get_database()
    counts = {}
    users: list[str] = []
    for size in (1, 5):
        while len(users) < size:
            users.append(_user(f"member-{len(users)}"))
            await connection.connect(users[-1])
        for user in users:
            await connection.notify(user)
        connection.during_discovery = {user: [lambda user=user: connection.notify(user)] for user in users}
        statements.clear()
        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            assert await connection.poll() == size
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        counts[size] = len(statements)
        assert sum("FROM mcp_credentials AS credential JOIN mcp_servers" in sql for sql in statements) == 1
        connection.advance(POLL_SECONDS)
    per_user = (counts[5] - counts[1]) / 4
    assert counts[1] - per_user == 2
