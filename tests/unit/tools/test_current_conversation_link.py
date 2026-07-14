"""Unit tests for ``get_current_conversation_link``."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_agent_id, set_auth_principal
from framework.database.base import ConversationData
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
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


def _make_conversation(conv_id: str = "conv_abc", title: str = "Renewal [Plan]") -> ConversationData:
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    return ConversationData(
        id=conv_id,
        user_id=canonical_test_user_id("u1"),
        agent_id="MainAgent",
        title=title,
        created_at=now,
        updated_at=now,
    )


def _runtime():
    return build_tool_runtime_context(call_id="call_conversation_link", conversation_id="conv_abc")


async def test_returns_authenticated_link_formats(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://syncly.test")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)) as mock_verify,
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation("conv_abc")),
        ) as mock_get,
    ):
        result = await ccl.get_current_conversation_link(label="Share [plan]", runtime=_runtime())

    assert result["conversation_id"] == "conv_abc"
    assert result["url"] == "https://syncly.test/agent/c/conv_abc"
    assert result["formats"] == {
        "plain_text": "Share [plan]: https://syncly.test/agent/c/conv_abc",
        "markdown": "[Share \\[plan\\]](https://syncly.test/agent/c/conv_abc)",
        "slack_mrkdwn": "<https://syncly.test/agent/c/conv_abc|Share [plan]>",
        "html": '<a href="https://syncly.test/agent/c/conv_abc">Share [plan]</a>',
    }
    mock_verify.assert_awaited_once_with("conv_abc", canonical_test_user_id("u1"), required_access_level="viewer")
    mock_get.assert_awaited_once_with("conv_abc")


async def test_uses_agent_supplied_label(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://app.syncly.test")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation(title="Renewal <next> | options")),
        ),
    ):
        result = await ccl.get_current_conversation_link(
            label="Follow up on renewal <next> | options",
            runtime=_runtime(),
        )

    assert result["url"] == "https://app.syncly.test/agent/c/conv_abc"
    assert (
        result["formats"]["markdown"]
        == "[Follow up on renewal <next> | options](https://app.syncly.test/agent/c/conv_abc)"
    )
    assert (
        result["formats"]["slack_mrkdwn"]
        == "<https://app.syncly.test/agent/c/conv_abc|Follow up on renewal &lt;next&gt; / options>"
    )
    assert (
        result["formats"]["html"]
        == '<a href="https://app.syncly.test/agent/c/conv_abc">Follow up on renewal &lt;next&gt; | options</a>'
    )


async def test_requires_conversation_context():
    with pytest.raises(ToolError, match="requires conversation context"):
        await ccl.get_current_conversation_link(
            label="Conversation",
            runtime=build_tool_runtime_context(call_id="call_conversation_link"),
        )


@pytest.mark.parametrize("label", ["", " share this ", "line one\nline two", "x" * (ccl._MAX_LABEL_CHARS + 1)])
async def test_rejects_invalid_label_before_access_check(monkeypatch, label):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://syncly.test")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)) as mock_verify,
        patch.object(ccl.ConversationService, "get_conversation", new=AsyncMock()) as mock_get,
        pytest.raises(ToolError, match="label"),
    ):
        await ccl.get_current_conversation_link(label=label, runtime=_runtime())

    mock_verify.assert_not_awaited()
    mock_get.assert_not_awaited()


async def test_requires_user_context():
    set_auth_principal(None)
    set_agent_id("MainAgent")

    with pytest.raises(ToolError, match="requires user_id context"):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime())


async def test_denied_conversation_access_is_reported_as_not_found(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://syncly.test")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=False)),
        patch.object(ccl.ConversationService, "get_conversation", new=AsyncMock()) as mock_get,
        pytest.raises(ToolError, match="Conversation not found"),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime())

    mock_get.assert_not_awaited()


async def test_requires_configured_base_url_outside_local_development():
    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation()),
        ),
        pytest.raises(ToolError, match="AGENTFLOW_WEB_BASE_URL is required"),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime())


@pytest.mark.parametrize(
    ("base_url", "error"),
    [
        ("", "must not be empty"),
        (" https://syncly.test", "must not contain surrounding whitespace"),
        ("syncly.test", "absolute http\\(s\\) URL"),
        ("ftp://syncly.test", "absolute http\\(s\\) URL"),
        ("https://:443", "absolute http\\(s\\) URL"),
        ("https://syncly.test:abc", "valid URL origin"),
        ("https://syncly.test:99999", "valid URL origin"),
        ("https://user:pass@syncly.test", "cannot include userinfo"),
        ("https://@syncly.test", "cannot include userinfo"),
        ("https://syncly.test/app", "must be an origin without a path"),
        ("https://syncly.test/", "must not have a trailing slash"),
        ("https://syncly.test?next=/agent", "cannot include a query string or fragment"),
    ],
)
async def test_rejects_invalid_base_urls(monkeypatch, base_url, error):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", base_url)

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation()),
        ),
        pytest.raises(ToolError, match=error) as exc_info,
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime())

    assert exc_info.value.details == {}


async def test_blank_base_url_is_rejected(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "")

    with (
        patch.object(ccl, "verify_conversation_access", new=AsyncMock(return_value=True)),
        patch.object(
            ccl.ConversationService,
            "get_conversation",
            new=AsyncMock(return_value=_make_conversation()),
        ),
        pytest.raises(ToolError, match="must not be empty"),
    ):
        await ccl.get_current_conversation_link(label="Conversation", runtime=_runtime())


async def test_tool_schema_requires_label():
    schema = ccl.get_current_conversation_link.get().input_schema_openai

    assert schema["required"] == ["label"]


async def test_tool_description_carries_medium_guidance():
    description = ccl.get_current_conversation_link.get().description

    assert "slack_mrkdwn for Slack" in description
    assert "Links are not public share tokens" in description
