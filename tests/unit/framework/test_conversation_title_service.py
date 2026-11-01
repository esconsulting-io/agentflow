import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.services.conversation_title_service import ConversationTitleService

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_get_title_uses_tenant_scoped_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = {"value": "tenant-a"}
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: tenant["value"],
    )
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(title="Original title"),
            SimpleNamespace(title="Renamed elsewhere"),
        ]
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        get_conversation,
    )

    service = ConversationTitleService()

    assert await service.get_title("conv_1") == "Original title"
    assert await service.get_title("conv_1") == "Original title"
    assert get_conversation.await_count == 1

    tenant["value"] = "tenant-b"
    assert await service.get_title("conv_1") == "Renamed elsewhere"
    assert get_conversation.await_count == 2


@pytest.mark.asyncio
async def test_get_title_cache_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    now = {"value": 1000.0}
    monkeypatch.setattr("framework.services.conversation_title_service.time.monotonic", lambda: now["value"])
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(title="Original title"),
            SimpleNamespace(title="Renamed after ttl"),
        ]
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        get_conversation,
    )

    service = ConversationTitleService()

    assert await service.get_title("conv_1") == "Original title"
    now["value"] += 301.0
    assert await service.get_title("conv_1") == "Renamed after ttl"
    assert get_conversation.await_count == 2


@pytest.mark.asyncio
async def test_get_title_does_not_cache_auto_title_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )
    get_conversation = AsyncMock(
        side_effect=[
            SimpleNamespace(title="New Conversation"),
            SimpleNamespace(title="Quarterly renewal plan"),
        ]
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        get_conversation,
    )

    service = ConversationTitleService()

    assert await service.get_title("conv_1") == "New Conversation"
    assert await service.get_title("conv_1") == "Quarterly renewal plan"
    assert get_conversation.await_count == 2


@pytest.mark.asyncio
async def test_setting_auto_title_placeholder_evicts_cached_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )
    update_conversation = AsyncMock()
    get_conversation = AsyncMock(return_value=SimpleNamespace(title="Quarterly renewal plan"))
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.update_conversation",
        update_conversation,
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        get_conversation,
    )

    service = ConversationTitleService()
    await service.set_title("conv_1", "Stale title")
    await service.set_title("conv_1", "New Conversation")

    assert await service.get_title("conv_1") == "Quarterly renewal plan"
    assert update_conversation.await_count == 2
    get_conversation.assert_awaited_once_with("conv_1")


@pytest.mark.asyncio
async def test_get_title_caches_under_initial_tenant_when_context_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = {"value": "tenant-a"}
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: tenant["value"],
    )

    async def _get_conversation(_conversation_id: str) -> SimpleNamespace:
        tenant["value"] = "tenant-b"
        return SimpleNamespace(title="Tenant A title")

    get_conversation = AsyncMock(side_effect=_get_conversation)
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        get_conversation,
    )

    service = ConversationTitleService()

    assert await service.get_title("conv_1") == "Tenant A title"
    tenant["value"] = "tenant-a"
    assert await service.get_title("conv_1") == "Tenant A title"
    assert get_conversation.await_count == 1


@pytest.mark.asyncio
async def test_generate_title_inflight_is_tenant_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = {"value": "tenant-a"}
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: tenant["value"],
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        AsyncMock(return_value=None),
    )

    service = ConversationTitleService()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    calls: list[str] = []

    async def _do_generate_title(
        _message: str,
        _conversation_id: str,
        _max_length: int,
        *,
        cache_tenant: str | None = None,
    ) -> str:
        tenant_at_start = cache_tenant or tenant["value"]
        calls.append(tenant_at_start)
        if tenant_at_start == "tenant-a":
            first_started.set()
            await release_first.wait()
        return f"{tenant_at_start} title"

    monkeypatch.setattr(service, "_do_generate_title", _do_generate_title)

    task_a = asyncio.create_task(service.generate_title("hello", "conv_1"))
    await first_started.wait()

    tenant["value"] = "tenant-b"
    result_b = await service.generate_title("hello", "conv_1")

    release_first.set()
    result_a = await task_a

    assert result_a == "tenant-a title"
    assert result_b == "tenant-b title"
    assert calls == ["tenant-a", "tenant-b"]


@pytest.mark.asyncio
async def test_generate_title_keeps_existing_title_without_force(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ConversationTitleService()
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value="QBR Prep"))
    generate_title = AsyncMock()
    monkeypatch.setattr(service, "_do_generate_title", generate_title)

    assert await service.generate_title("Discuss a new topic", "conv_1") == "QBR Prep"
    generate_title.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_title_concurrent_first_messages_run_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )

    get_conversation_started = asyncio.Event()
    release_get_conversation = asyncio.Event()

    async def _get_conversation(_conversation_id: str) -> None:
        # Hold inside the DB round-trip so a second concurrent call reaches the
        # dedup critical section while the first is still mid-lookup.
        get_conversation_started.set()
        await release_get_conversation.wait()
        return None

    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        AsyncMock(side_effect=_get_conversation),
    )

    service = ConversationTitleService()
    generate_calls = 0

    async def _do_generate_title(
        _message: str,
        _conversation_id: str,
        _max_length: int,
        *,
        cache_tenant: str | None = None,
    ) -> str:
        nonlocal generate_calls
        generate_calls += 1
        return "Concurrent title"

    monkeypatch.setattr(service, "_do_generate_title", _do_generate_title)

    task_first = asyncio.create_task(service.generate_title("hello", "conv_1"))
    await get_conversation_started.wait()
    task_second = asyncio.create_task(service.generate_title("hello", "conv_1"))

    release_get_conversation.set()
    results = await asyncio.gather(task_first, task_second)

    assert results == ["Concurrent title", "Concurrent title"]
    assert generate_calls == 1


@pytest.mark.asyncio
async def test_forced_title_waits_for_inflight_generation_then_replaces_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )

    service = ConversationTitleService()
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value=None))
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    messages: list[str] = []

    async def _do_generate_title(
        message: str,
        _conversation_id: str,
        _max_length: int,
        *,
        cache_tenant: str | None = None,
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


@pytest.mark.asyncio
async def test_persist_title_updates_cache_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )
    update_conversation = AsyncMock(return_value=None)
    get_conversation = AsyncMock(return_value=SimpleNamespace(title="Stale title"))
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.update_conversation",
        update_conversation,
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        get_conversation,
    )

    service = ConversationTitleService()
    await service.set_title("conv_1", "Fresh title")

    assert await service.get_title("conv_1") == "Fresh title"
    get_conversation.assert_not_awaited()
