"""The ``current_conversation`` prompt block replaces the retired ``get_current_conversation_link`` tool.

Runs against a disposable migrated tenant database: bootstrap converges the
real prompt compositions, the production registry renders and caches the block,
the real history rebuilder replays a stored call of the retired tool, and
LiteLLM's real Anthropic request transform proves the replayed history still
forms a valid provider request without the tool in the tool list.
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote
import uuid

from litellm.llms.anthropic.chat.transformation import AnthropicConfig
import pytest
import pytest_asyncio

from config import settings as config_settings
from framework.agents import history_rebuilder
from framework.agents.message_seq import strip_seq_keys
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import set_conversation_id
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.llm.litellm_service import _strip_internal_message_keys
from framework.models.enums import MessageRole, normalize_role
from framework.prompts.block_registry import prompt_block_registry
import framework.prompts.blocks  # noqa: F401 - discovers prompts/dynamic, including current_conversation
from framework.registry import tool_registry
from framework.services.conversation_service import ConversationService
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.conversation_history import insert_historical_conversation_parts

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ORIGIN = "https://app.agentflow.test"
_RETIRED_TOOL = "get_current_conversation_link"
_GUIDANCE = (
    "Use this when the user asks for a link to this conversation. It is not public: recipients must sign in and "
    "already have viewer access. Format it for the destination: Slack <url|label> (replace | in the label), "
    'Markdown [label](url) (escape [ and ]), HTML <a href="url">label</a> (HTML-escape the label). '
    "Past conversations have no link."
)
_SYSTEM_AGENTS = (
    "MainAgent",
    "DefaultSubAgent",
    "ResearchAgent",
    "SlackAgent",
    "ArtifactAuthorAgent",
    "ModelCouncilAgent",
)


@pytest_asyncio.fixture
async def bootstrapped_tenant(processing_tenant: str, monkeypatch: pytest.MonkeyPatch) -> str:
    register_runtime_catalog_modules()
    await bootstrap_tenant(await get_database())
    monkeypatch.setattr(config_settings, "WEB_BASE_URL", _ORIGIN)
    try:
        yield processing_tenant
    finally:
        set_conversation_id(None)


async def _render(agent_name: str, conversation_id: str | None) -> str | None:
    set_conversation_id(conversation_id)
    blocks = await prompt_block_registry.build_blocks(agent_name, names=["current_conversation"], raise_on_error=True)
    return blocks.get("current_conversation")


def _expected(conversation_id: str) -> str:
    return (
        "<current_conversation>\n"
        f"url: {_ORIGIN}/agent/c/{quote(conversation_id, safe='')}\n"
        f"{_GUIDANCE}\n"
        "</current_conversation>"
    )


async def test_bootstrap_assigns_block_to_every_agent(bootstrapped_tenant: str) -> None:
    db = await get_database()
    for agent_name in _SYSTEM_AGENTS:
        agent = await db.get_agent_by_name(agent_name)
        assert agent is not None
        config = await db.get_prompt_config(agent.id, None)
        assert config is not None
        assert "current_conversation" in config.block_ids, agent_name


async def test_block_renders_exact_url_per_conversation(bootstrapped_tenant: str) -> None:
    first = f"conv {uuid.uuid4().hex}/a"
    second = f"conv-{uuid.uuid4().hex}"

    assert await _render("MainAgent", first) == _expected(first)
    assert await _render("MainAgent", second) == _expected(second)
    # Second read of the first conversation comes from the per-conversation cache entry, not the latest render.
    assert await _render("MainAgent", first) == _expected(first)
    assert _expected(first) != _expected(second)


async def test_block_says_links_are_not_configured_without_origin(
    bootstrapped_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_settings, "WEB_BASE_URL", None)

    assert await _render("DefaultSubAgent", f"conv-{uuid.uuid4().hex}") == (
        "<current_conversation>Conversation links are not configured in this deployment; "
        "do not invent one.</current_conversation>"
    )


async def test_block_is_omitted_without_a_conversation(bootstrapped_tenant: str) -> None:
    assert await _render("MainAgent", None) is None


async def test_stored_retired_tool_call_replays_into_a_valid_provider_request(bootstrapped_tenant: str) -> None:
    assert tool_registry.get_tool(_RETIRED_TOOL) is None
    conversation = await ConversationService.create_conversation(title="retired link replay")
    started_at = datetime(2026, 9, 1, 12, 0, 0)
    stored_result = {
        "conversation_id": conversation.id,
        "url": f"{_ORIGIN}/agent/c/{conversation.id}",
        "formats": {"slack_mrkdwn": f"<{_ORIGIN}/agent/c/{conversation.id}|Q3 plan>"},
    }
    try:
        for part in (
            ConversationPartData(
                id=f"u1-{conversation.id}",
                conversation_id=conversation.id,
                part_type="user",
                seq=1,
                content="Give me a Slack link to this conversation",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"tr-{conversation.id}",
                conversation_id=conversation.id,
                part_type="tool_request",
                seq=2,
                call_id="call_link_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name=_RETIRED_TOOL,
                input_data={"label": "Q3 plan"},
                status="running",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"tp-{conversation.id}",
                conversation_id=conversation.id,
                part_type="tool_response",
                seq=3,
                call_id="call_link_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name=_RETIRED_TOOL,
                output_data=stored_result,
                status="completed",
                started_at=started_at,
            ),
            ConversationPartData(
                id=f"a1-{conversation.id}",
                conversation_id=conversation.id,
                part_type="agent_text",
                seq=4,
                call_id="root_1",
                content=stored_result["formats"]["slack_mrkdwn"],
                started_at=started_at,
            ),
        ):
            await insert_historical_conversation_parts(part)

        history = await history_rebuilder.rebuild(conversation.id)

        tool_calls = [call for message in history for call in message.get("tool_calls") or []]
        assert [call["function"]["name"] for call in tool_calls] == [_RETIRED_TOOL]
        tool_messages = [message for message in history if normalize_role(message.get("role")) == MessageRole.TOOL]
        assert [message["tool_call_id"] for message in tool_messages] == [tool_calls[0]["id"]]
        assert stored_result["url"] in tool_messages[0]["content"]

        wire: list[dict] = [{"role": MessageRole.SYSTEM, "content": "You are AgentFlow's root agent."}]
        for message in strip_seq_keys(history):
            outbound = dict(message)
            outbound["role"] = normalize_role(outbound.get("role"))
            _strip_internal_message_keys(outbound, keep_runtime_context_marker=False)
            wire.append(outbound)
        wire.append({"role": MessageRole.USER, "content": "Now share it as Markdown instead."})

        read_conversation = tool_registry.get_tool("read_conversation")
        assert read_conversation is not None
        config = AnthropicConfig()
        model = "claude-haiku-4-5-20251001"
        optional_params = config.map_openai_params(
            non_default_params={"tools": [read_conversation.get_tool_definition()], "max_tokens": 256},
            optional_params={},
            model=model,
            drop_params=False,
        )
        body = config.transform_request(
            model=model, messages=wire, optional_params=optional_params, litellm_params={}, headers={}
        )

        assert [tool["name"] for tool in body["tools"]] == ["read_conversation"]
        blocks = [block for message in body["messages"] for block in message["content"] if isinstance(block, dict)]
        tool_use = [block for block in blocks if block.get("type") == "tool_use"]
        tool_result = [block for block in blocks if block.get("type") == "tool_result"]
        assert [block["name"] for block in tool_use] == [_RETIRED_TOOL]
        assert [block["tool_use_id"] for block in tool_result] == [tool_use[0]["id"]]
        assert body["messages"][-1]["role"] == "user"
    finally:
        await ConversationService.delete_conversation(conversation.id)
