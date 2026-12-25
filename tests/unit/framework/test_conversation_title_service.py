import asyncio
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents.conversation_title_service import ConversationTitleService
from agentflow_core.context import tool_context
from agentflow_core.database import connection
from agentflow_core.tenant_scope import CURRENT_TENANT


@pytest.fixture(autouse=True)
def title_tenant():
    token = connection.set_current_tenant("tenant-a")
    execution = tool_context.current_tenant_id.set(None)
    principal = tool_context.current_auth_principal.set(None)
    try:
        yield
    finally:
        tool_context.current_auth_principal.reset(principal)
        tool_context.current_tenant_id.reset(execution)
        CURRENT_TENANT.reset(token)


async def test_generate_title_keeps_existing_title_without_force(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ConversationTitleService()
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value="QBR Prep"))

    assert await service.generate_title("Discuss a new topic", "conv_1") == "QBR Prep"


async def test_forced_title_waits_for_inflight_generation_then_replaces_it(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ConversationTitleService()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    messages: list[str] = []

    async def _do_generate_title(
        message: str,
        _conversation_id: str,
        _max_length: int,
        *,
        tenant_id: str,
        force: bool = False,
        user_seq: int | None = None,
        claim_token: str | None = None,
    ) -> str:
        messages.append(message)
        if message == "Old topic":
            first_started.set()
            await release_first.wait()
        return message

    monkeypatch.setattr(service, "_do_generate_title", _do_generate_title)

    initial = asyncio.create_task(service.generate_title("Old topic", "conv_1"))
    await first_started.wait()
    forced = asyncio.create_task(service.generate_title("New topic", "conv_1", force=True))

    release_first.set()

    assert await initial == "Old topic"
    assert await forced == "New topic"
    assert messages == ["Old topic", "New topic"]


async def test_same_conversation_id_in_different_tenants_never_shares_title_generation(monkeypatch):
    from agentflow_core.config.settings import settings

    service = ConversationTitleService()
    started = {tenant: asyncio.Event() for tenant in ("tenant-a", "tenant-b")}
    release = asyncio.Event()

    async def generate(_message, _conversation_id, _max_length, *, tenant_id, **_kwargs):
        assert connection.require_resolved_tenant_name() == tenant_id
        started[tenant_id].set()
        await release.wait()
        assert connection.require_resolved_tenant_name() == tenant_id
        return f"Title for {tenant_id}"

    monkeypatch.setattr(service, "_do_generate_title", generate)
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "configured")
    # These standalone calls have configured DB identities, without an explicit DB ContextVar.
    token = connection.set_current_tenant(None)
    tasks = []
    try:
        for tenant in started:
            monkeypatch.setenv("TENANT", tenant)
            task = asyncio.create_task(service.generate_title("Same message", "same-conversation"))
            tasks.append(task)
            await asyncio.wait_for(started[tenant].wait(), timeout=2)
        release.set()
        assert await asyncio.gather(*tasks) == ["Title for tenant-a", "Title for tenant-b"]
        assert service._inflight == {}
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        CURRENT_TENANT.reset(token)
