"""Unit tests for ``get_current_conversation_link``."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from framework.context.tool_context import clear_context, set_agent_id, set_auth_principal
from framework.database.base import ConversationData
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.conversations import current_conversation_link as ccl

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _conversation_link_context(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id="MainAgent"
    )
    monkeypatch.delenv("AGENTFLOW_WEB_BASE_URL", raising=False)
    yield
    clear_context()


@pytest.fixture
def conversation_id() -> str:
    return str(uuid4())


def _make_conversation(conv_id: str) -> ConversationData:
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    return ConversationData(
        id=conv_id,
        user_id=canonical_test_user_id("u1"),
        agent_id="MainAgent",
        title="Renewal plan",
        created_at=now,
        updated_at=now,
    )


def _runtime(conversation_id: str):
    return build_tool_runtime_context(call_id=build_call_id("conversation_link"), conversation_id=conversation_id)


async def test_returns_link_formats_and_access_contract(monkeypatch, conversation_id: str):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://syncly.test")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)) as mock_verify,
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id)),
        ) as mock_get,
    ):
        result = await ccl.get_current_conversation_link(
            label="Share [plan] <next> | options",
            runtime=_runtime(conversation_id),
        )

    assert result["conversation_id"] == conversation_id
    assert result["url"] == f"https://syncly.test/agent/c/{conversation_id}"
    assert result["formats"] == {
        "plain_text": f"Share [plan] <next> | options: https://syncly.test/agent/c/{conversation_id}",
        "markdown": f"[Share \\[plan\\] <next> | options](https://syncly.test/agent/c/{conversation_id})",
        "slack_mrkdwn": (f"<https://syncly.test/agent/c/{conversation_id}|Share [plan] &lt;next&gt; / options>"),
        "html": (f'<a href="https://syncly.test/agent/c/{conversation_id}">Share [plan] &lt;next&gt; | options</a>'),
    }
    assert result["access"] == {
        "requires_authentication": True,
        "required_conversation_access": "viewer",
        "public_share_token": False,
    }
    mock_verify.assert_awaited_once_with(
        conversation_id,
        canonical_test_user_id("u1"),
        required_access_level="viewer",
    )
    mock_get.assert_awaited_once_with(conversation_id)


async def test_requires_conversation_context():
    with pytest.raises(ToolError, match="requires conversation context"):
        await ccl.get_current_conversation_link(
            label="Conversation",
            runtime=build_tool_runtime_context(call_id="call_conversation_link"),
        )


@pytest.mark.parametrize("label", ["", " share this ", "line one\nline two", "x" * 121])
async def test_tool_argument_schema_rejects_invalid_labels(label: str):
    with pytest.raises(ValueError):
        ccl.get_current_conversation_link._tool.args_schema.model_validate({"label": label})


async def test_requires_user_context(conversation_id: str):
    set_auth_principal(None)
    set_agent_id("MainAgent")

    with pytest.raises(ToolError, match="requires user_id context"):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime(conversation_id))


async def test_denied_conversation_access_is_reported_as_not_found(monkeypatch, conversation_id: str):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://syncly.test")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=False)),
        patch.object(ccl.ConversationService, "get_conversation", new=AsyncMock()) as mock_get,
        pytest.raises(ToolError, match="Conversation not found"),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime(conversation_id))

    mock_get.assert_not_awaited()


async def test_inactive_conversation_is_reported_as_not_found(monkeypatch, conversation_id: str):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://syncly.test")
    conversation = _make_conversation(conversation_id)
    conversation.is_active = False

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=conversation),
        ),
        pytest.raises(ToolError, match="Conversation not found"),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime(conversation_id))


async def test_requires_configured_base_url_outside_local_development(conversation_id: str):
    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id)),
        ),
        pytest.raises(ToolError, match="AGENTFLOW_WEB_BASE_URL is required"),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime(conversation_id))


@pytest.mark.parametrize("tenant", ["acme", "north-star", "2nd-team"])
async def test_tenant_origin_uses_authenticated_context(monkeypatch, conversation_id: str, tenant: str):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://{tenant}.app.example.test")
    set_full_context_fixture(
        bearer_token=None, tenant_id=tenant, user_id=canonical_test_user_id("u1"), agent_id="MainAgent"
    )

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id)),
        ),
    ):
        result = await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime(conversation_id))

    url = f"https://{tenant}.app.example.test/agent/c/{conversation_id}"
    assert result["url"] == url
    assert result["formats"] == {
        "plain_text": f"Conversation: {url}",
        "markdown": f"[Conversation]({url})",
        "slack_mrkdwn": f"<{url}|Conversation>",
        "html": f'<a href="{url}">Conversation</a>',
    }


@pytest.mark.parametrize("tenant", [None, "other.example", "user@other", "../other", "-invalid", "A-Team", "x" * 64])
async def test_tenant_origin_rejects_missing_or_invalid_dns_label(monkeypatch, tenant):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://{tenant}.app.example.test")
    monkeypatch.setattr(ccl, "get_tenant_id", lambda: tenant)

    with pytest.raises(ToolError, match="requires a tenant context containing one lowercase DNS label"):
        ccl._configured_web_base_url()


@pytest.mark.parametrize(
    "base_url",
    [
        "",
        " https://syncly.test",
        "ftp://syncly.test",
        "https://syncly.test:99999",
        "https://user:pass@syncly.test",
        "https://syncly.test/",
        "https://syncly.test?next=/agent",
        "https://prefix-{tenant}.example.test",
        "https://{tenant}.{tenant}.example.test",
        "https://{other}.example.test",
    ],
)
async def test_rejects_invalid_base_urls(monkeypatch, base_url, conversation_id: str):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", base_url)

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(conversation_id)),
        ),
        pytest.raises(ToolError),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime(conversation_id))
