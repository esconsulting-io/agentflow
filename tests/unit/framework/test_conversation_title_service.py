import asyncio
from unittest.mock import AsyncMock

import pytest

from framework.services.conversation_title_service import ConversationTitleService

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_generate_title_keeps_existing_title_without_force(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ConversationTitleService()
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value="QBR Prep"))

    assert await service.generate_title("Discuss a new topic", "conv_1") == "QBR Prep"


@pytest.mark.asyncio
async def test_forced_title_waits_for_inflight_generation_then_replaces_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "framework.services.conversation_title_service.get_tenant_id",
        lambda: "tenant-a",
    )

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
