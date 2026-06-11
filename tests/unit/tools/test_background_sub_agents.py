from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_full_context
from framework.database.base import AGENT_REASONING_PART_TYPE, AGENT_TEXT_PART_TYPE
from framework.exceptions import ToolError
from tools.internal import background_sub_agents
from tools.internal.background_sub_agents import (
    _bounded_terminal_output,
    _build_progress_context,
    _elapsed_seconds_since,
)


def _part(part_type: str, content: str | None = None, **kwargs):
    return SimpleNamespace(part_type=part_type, content=content, **kwargs)


def test_build_progress_context_uses_agent_text_and_skips_reasoning_parts():
    messages = _build_progress_context(
        [
            _part("user", "Start the research."),
            _part(AGENT_REASONING_PART_TYPE, "Private scratchpad."),
            _part(AGENT_TEXT_PART_TYPE, "I found the first source."),
            _part(AGENT_TEXT_PART_TYPE, "I am checking the second source."),
        ]
    )

    assert messages == [
        {"role": "user", "content": "Start the research."},
        {"role": "assistant", "content": "I found the first source.\n\nI am checking the second source."},
    ]


def test_build_progress_context_folds_tool_activity_after_agent_text():
    messages = _build_progress_context(
        [
            _part(AGENT_TEXT_PART_TYPE, "Searching now."),
            _part("tool_request", tool_name="search_web", input_data={"query": "reasoning parts"}),
            _part("tool_response", tool_name="search_web", output_data={"count": 3}),
        ]
    )

    assert messages[0]["role"] == "assistant"
    assert messages[0]["content"].startswith("Searching now.\n\n[Called tool: search_web]")
    assert messages[1] == {"role": "user", "content": "[Tool result: search_web] {'count': 3}"}


def test_build_progress_context_redacts_tool_inputs_and_outputs():
    messages = _build_progress_context(
        [
            _part(
                "tool_request",
                tool_name="search_web",
                input_data={"query": "renewal", "api_key": "secret-value"},
            ),
            _part(
                "tool_response",
                tool_name="search_web",
                output_data={"authorization": "Bearer secret-token", "count": 3},
            ),
        ]
    )

    rendered = "\n".join(message["content"] for message in messages)
    assert "secret-value" not in rendered
    assert "secret-token" not in rendered
    assert "[REDACTED]" in rendered


def test_build_progress_context_sanitizes_leaked_tool_call_artifacts():
    # Public-text tool-call protocol leak shape (see tests/unit/framework/test_prompts_utils.py).
    leak = 'to=get_email leaked-protocol-fragment json {"email_id":"bf93c464-9241-4f0e-4ba'
    messages = _build_progress_context([_part(AGENT_TEXT_PART_TYPE, f"Reading the inbox. {leak}")])

    assert messages == [{"role": "assistant", "content": "Reading the inbox. [corrupted tool-call artifact removed]"}]


def test_bounded_terminal_output_truncates_large_payload():
    compacted, was_truncated = _bounded_terminal_output({"items": ["x" * 1000] * 30})

    assert was_truncated is True
    assert compacted["truncated"] is True
    assert len(compacted["preview"]) < 13000


def test_bounded_terminal_output_does_not_redact_actual_result_payload():
    output, was_truncated = _bounded_terminal_output({"token": "keep-visible-result"})

    assert was_truncated is False
    assert output == {"token": "keep-visible-result"}


@pytest.mark.asyncio
async def test_execution_state_snapshot_scopes_call_id_to_conversation(monkeypatch):
    started_at = datetime.now(timezone.utc)

    class _FakeDB:
        async def get_parts_by_call_id(self, _call_id: str):
            return [
                _part(
                    "tool_request",
                    id="wrong-conv-part",
                    conversation_id="other_conv",
                    status="running",
                    seq=1,
                    started_at=started_at,
                    completed_at=None,
                ),
                _part(
                    "tool_response",
                    id="right-conv-part",
                    conversation_id="conv_1",
                    status="completed",
                    seq=2,
                    started_at=started_at,
                    completed_at=started_at,
                ),
            ]

    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=_FakeDB()))

    snapshot = await background_sub_agents._execution_state_snapshot(
        {"conversation_id": "conv_1", "tool_call_id": "tool_call_1"}
    )

    assert snapshot == {
        "part_id": "right-conv-part",
        "part_type": "tool_response",
        "status": "completed",
        "seq": 2,
        "started_at": started_at.isoformat(),
        "completed_at": started_at.isoformat(),
    }


def test_message_mode_is_exact():
    with pytest.raises(ToolError, match="mode must be"):
        background_sub_agents._require_message_mode(" SEND ")


def test_progress_question_rejects_overlong_question():
    with pytest.raises(ToolError, match="question cannot exceed"):
        background_sub_agents._progress_question_or_default("x" * 1001)


def test_elapsed_seconds_since_accepts_naive_database_timestamps():
    value = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)

    elapsed = _elapsed_seconds_since(value)

    assert elapsed is not None
    assert elapsed >= 0


@pytest.mark.asyncio
async def test_fetch_sub_agent_progress_uses_llm_history(monkeypatch):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")
    captured: dict[str, object] = {}

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": "user_1",
            "started_at": datetime.now(timezone.utc),
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "conversation_id": "conv_1",
                    "tool_call_id": "sub_call_1",
                    "tool_name": "ResearchAgent",
                },
            },
        }

    async def _get_parts(_conversation_id: str, **_kwargs):
        return [
            _part("user", "Research ACME renewal risk."),
            _part(AGENT_TEXT_PART_TYPE, "I reviewed the account notes."),
        ]

    class _FakeLLM:
        async def create_chat_completion(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="I reviewed notes and am checking risks."))]
            )

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(
        background_sub_agents,
        "_execution_state_snapshot",
        AsyncMock(return_value={"part_id": "sub_call_1", "status": "running", "seq": 12}),
    )
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        _get_parts,
    )
    monkeypatch.setattr(
        "framework.services.service_registry.ServiceRegistry.get",
        lambda *_args, **_kwargs: _FakeLLM(),
    )

    try:
        result = await background_sub_agents.fetch_sub_agent_progress(
            "task_1",
            question="What should I tell the user?",
        )
    finally:
        clear_context()

    assert result["summary"] == "I reviewed notes and am checking risks."
    assert result["summary_mode"] == "llm"
    assert result["question"] == "What should I tell the user?"
    assert result["next_check_after_seconds"] == 5
    assert result["stale_after_seconds"] == 900
    assert result["execution_state"] == {"part_id": "sub_call_1", "status": "running", "seq": 12}
    assert captured["tenant_id"] == "tenant_1"
    assert captured["messages"][-1] == {"role": "user", "content": "What should I tell the user?"}


@pytest.mark.asyncio
async def test_fetch_sub_agent_progress_reports_queued_without_llm(monkeypatch):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")

    async def _get_status(_task_id: str):
        return {
            "status": "queued",
            "created_by_user_id": "user_1",
            "created_at": datetime.now(timezone.utc),
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "conversation_id": "conv_1",
                    "tool_call_id": "sub_call_1",
                    "tool_name": "ResearchAgent",
                },
            },
        }

    async def _unexpected_get_parts(*_args, **_kwargs):
        raise AssertionError("queued progress must not load history")

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "_execution_state_snapshot", AsyncMock())
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        _unexpected_get_parts,
    )

    try:
        result = await background_sub_agents.fetch_sub_agent_progress("task_queued")
    finally:
        clear_context()

    assert result["status"] == "queued"
    assert result["summary_mode"] == "status"
    assert result["next_check_after_seconds"] == 5
    assert result["stale_after_seconds"] == 900
    assert "queued" in result["summary"]


@pytest.mark.asyncio
async def test_background_task_status_accepts_naive_database_timestamps(monkeypatch):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")
    naive_started_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": "user_1",
            "started_at": naive_started_at,
            "metadata": {
                "operation": "tool_async",
                "config": {
                    "agent_id": "parent_agent",
                    "conversation_id": "conv_1",
                    "tool_call_id": "tool_call_1",
                    "tool_name": "search_web",
                },
            },
        }

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(
        background_sub_agents,
        "_execution_state_snapshot",
        AsyncMock(return_value={"part_id": "tool_call_1", "status": "running", "seq": 3}),
    )

    try:
        result = await background_sub_agents.get_background_sub_agent_result("task_1", conversation_id="conv_1")
    finally:
        clear_context()

    assert result["status"] == "running"
    assert result["running_for_seconds"] >= 0
    assert result["operation"] == "tool_async"
    assert result["conversation_id"] == "conv_1"
    assert result["next_check_after_seconds"] == 5
    assert result["execution_state"] == {"part_id": "tool_call_1", "status": "running", "seq": 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["fetch_sub_agent_progress", "message_sub_agent"])
async def test_sub_agent_message_tools_reject_plain_tool_async_jobs(monkeypatch, tool_name):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": "user_1",
            "metadata": {
                "operation": "tool_async",
                "config": {
                    "conversation_id": "conv_1",
                    "tool_call_id": "tool_call_1",
                    "tool_name": "search_web",
                },
            },
        }

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)

    try:
        with pytest.raises(ToolError, match="sub_agent_async"):
            if tool_name == "fetch_sub_agent_progress":
                await background_sub_agents.fetch_sub_agent_progress("task_tool")
            else:
                await background_sub_agents.message_sub_agent("task_tool", "Any update?")
    finally:
        clear_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["fetch_sub_agent_progress", "message_sub_agent"])
async def test_sub_agent_message_tools_reject_cross_conversation_jobs(monkeypatch, tool_name):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": "user_1",
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "agent_id": "parent_agent",
                    "conversation_id": "other_conv",
                    "tool_call_id": "sub_call_1",
                    "tool_name": "ResearchAgent",
                },
            },
        }

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)

    try:
        with pytest.raises(ToolError, match="current conversation"):
            if tool_name == "fetch_sub_agent_progress":
                await background_sub_agents.fetch_sub_agent_progress("task_1", conversation_id="conv_1")
            else:
                await background_sub_agents.message_sub_agent("task_1", "Any update?", conversation_id="conv_1")
    finally:
        clear_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["fetch_sub_agent_progress", "message_sub_agent"])
async def test_sub_agent_message_tools_reject_cross_agent_jobs(monkeypatch, tool_name):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": "user_1",
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "agent_id": "other_agent",
                    "conversation_id": "conv_1",
                    "tool_call_id": "sub_call_1",
                    "tool_name": "ResearchAgent",
                },
            },
        }

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)

    try:
        with pytest.raises(ToolError, match="current agent"):
            if tool_name == "fetch_sub_agent_progress":
                await background_sub_agents.fetch_sub_agent_progress("task_1", conversation_id="conv_1")
            else:
                await background_sub_agents.message_sub_agent("task_1", "Any update?", conversation_id="conv_1")
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_message_sub_agent_persists_parent_message_metadata(monkeypatch):
    set_full_context(bearer_token=None, tenant_id="tenant_1", user_id="user_1", agent_id="parent_agent")
    created_parts = []

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": "user_1",
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "conversation_id": "conv_1",
                    "tool_call_id": "sub_call_1",
                    "root_call_id": "root_1",
                    "tool_name": "ResearchAgent",
                },
            },
        }

    class _FakeDB:
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(name="MainAgent")

        async def create_conversation_part(self, part):
            created_parts.append(part)
            return part

    async def _get_database():
        return _FakeDB()

    async def _reserve_conversation_part_seq_block(_conversation_id: str, block_size: int = 1):
        assert block_size == 1
        return 42

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.services.conversation_service.get_database", _get_database)
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
        _reserve_conversation_part_seq_block,
    )

    try:
        result = await background_sub_agents.message_sub_agent(
            "task_1",
            "Can you share a quick update?",
            mode="send",
        )
    finally:
        clear_context()

    assert result["sent"] is True
    assert result["mode"] == "send"
    assert result["delivery"] == "saved_for_next_turn"
    assert result["injected_seq"] == 42
    assert len(created_parts) == 1
    part = created_parts[0]
    assert part.part_type == "user"
    assert part.parent_call_id == "sub_call_1"
    assert part.content == "Can you share a quick update?"
    assert part.extra_metadata == {
        "injected": True,
        "message_kind": "parent_agent_message",
        "source": "parent_agent",
        "source_agent_name": "MainAgent",
        "message_mode": "send",
        "continue_after_reply": True,
    }
