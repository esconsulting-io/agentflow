"""The current_conversation block fills a {tenant} origin label from authenticated tenant context only."""

from __future__ import annotations

import pytest

from framework.context.tool_context import clear_context, set_conversation_id
from prompts.dynamic.current_conversation import PROMPT as current_conversation
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean_context():
    clear_context()
    yield
    clear_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", ["acme", "north-star", "2nd-team"])
async def test_tenant_origin_uses_authenticated_context(monkeypatch: pytest.MonkeyPatch, tenant: str) -> None:
    monkeypatch.setattr(current_conversation.settings, "WEB_BASE_URL", "https://{tenant}.app.example.test")
    set_full_context_fixture(
        bearer_token=None, tenant_id=tenant, user_id=canonical_test_user_id("u1"), agent_id="MainAgent"
    )
    set_conversation_id("conv-tenant-link")

    rendered = await current_conversation.render()

    assert "id: conv-tenant-link\n" in rendered
    assert f"url: https://{tenant}.app.example.test/agent/c/conv-tenant-link\n" in rendered


@pytest.mark.parametrize("tenant", [None, "other.example", "user@other", "../other", "-invalid", "A-Team", "x" * 64])
def test_tenant_origin_rejects_missing_or_invalid_dns_label(monkeypatch: pytest.MonkeyPatch, tenant) -> None:
    monkeypatch.setattr(current_conversation, "get_tenant_id", lambda: tenant)

    with pytest.raises(RuntimeError, match="requires a tenant context containing one lowercase DNS label"):
        current_conversation.conversation_url("https://{tenant}.app.example.test", "conv-test", tenant_id=tenant)


def test_plain_origin_is_used_without_tenant_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(current_conversation, "get_tenant_id", lambda: None)

    assert (
        current_conversation.conversation_url("https://app.example.test", "conv-test", tenant_id=None)
        == "https://app.example.test/agent/c/conv-test"
    )


@pytest.mark.asyncio
async def test_chat_identity_is_available_without_a_web_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(current_conversation.settings, "WEB_BASE_URL", None)
    set_conversation_id("conv-watcher-recipient")
    rendered = await current_conversation.render()
    assert "id: conv-watcher-recipient\n" in rendered
    assert "url:" not in rendered
