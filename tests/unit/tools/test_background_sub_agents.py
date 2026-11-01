import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context
from framework.database.base import AGENT_REASONING_PART_TYPE, AGENT_TEXT_PART_TYPE
from framework.exceptions import ToolError, ToolValidationError
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services.root_agent_follow_up_service import AgentFollowUpResult
from framework.tools.runtime_context import (
    ToolConversationContext,
    ToolExecutionContext,
    ToolRuntimeContext,
    build_tool_runtime_context,
)
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal import background_sub_agents
from tools.internal.background_sub_agents import (
    _build_progress_context,
    _elapsed_seconds_since,
)


@pytest.fixture(autouse=True)
def _isolate_conversation_wake_budget(monkeypatch):
    """Keep unit tests off the process-external conversation wake counter."""
    monkeypatch.setattr(
        background_sub_agents,
        "increment_conversation_wake_count",
        AsyncMock(return_value=1),
    )


@pytest.mark.parametrize(
    ("tool", "modes"),
    [
        (background_sub_agents.message_parent, ["send_and_continue", "send_and_wait"]),
        (background_sub_agents.message_sub_agent, ["send", "send_and_wait"]),
    ],
)
def test_message_tool_schema_states_timeout_applies_only_to_send_and_wait(tool, modes: list[str]) -> None:
    """Fails when the provider-facing message-tool schema stops stating which mode timeout_seconds belongs to."""
    properties = tool.get().get_tool_definition()["function"]["parameters"]["properties"]

    assert properties["mode"]["enum"] == modes
    assert properties["timeout_seconds"] == {
        "exclusiveMinimum": 0,
        "maximum": 300.0,
        "type": ["number", "null"],
        "default": None,
        "description": (
            "Optional wait timeout in seconds. Only valid when mode is 'send_and_wait'; otherwise omit it or pass null."
        ),
    }


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (background_sub_agents.message_parent, {"message": "Status?", "timeout_seconds": 30}),
        (background_sub_agents.message_sub_agent, {"task_id": "task_1", "message": "Status?", "timeout_seconds": 30}),
    ],
)
def test_message_tool_rejects_timeout_without_send_and_wait_at_the_tool_boundary(
    tool, arguments: dict[str, Any]
) -> None:
    """Fails when timeout_seconds on a non-waiting send gets past argument validation (it was silently ignored)."""
    with pytest.raises(ToolValidationError) as exc_info:
        tool.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


def _runtime() -> ToolRuntimeContext:
    return build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1")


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
async def test_get_sub_agent_progress_uses_llm_history(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    captured: dict[str, object] = {}

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": canonical_test_user_id("user_1"),
            "started_at": datetime.now(timezone.utc) - timedelta(hours=1),
            "heartbeat_at": datetime.now(timezone.utc),
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "agent_id": "parent_agent",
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
        result = await background_sub_agents.get_sub_agent_progress(
            "task_1",
            question="What should I tell the user?",
            runtime=_runtime(),
        )
    finally:
        clear_context()

    assert result["summary"] == "I reviewed notes and am checking risks."
    assert result["summary_mode"] == "llm"
    assert result["question"] == "What should I tell the user?"
    assert result["next_check_after_seconds"] == 5
    assert result["stale_after_seconds"] == 900
    assert result["stale"] is False
    assert result["execution_state"] == {"part_id": "sub_call_1", "status": "running", "seq": 12}
    assert captured["tenant_id"] == "tenant_1"
    assert captured["messages"][-1] == {"role": "user", "content": "What should I tell the user?"}


@pytest.mark.asyncio
async def test_get_sub_agent_progress_reports_queued_without_llm(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return {
            "status": "queued",
            "created_by_user_id": canonical_test_user_id("user_1"),
            "created_at": datetime.now(timezone.utc),
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "agent_id": "parent_agent",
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
        result = await background_sub_agents.get_sub_agent_progress("task_queued", runtime=_runtime())
    finally:
        clear_context()

    assert result["status"] == "queued"
    assert result["summary_mode"] == "status"
    assert result["next_check_after_seconds"] == 5
    assert result["stale_after_seconds"] == 900
    assert "queued" in result["summary"]
    # Status summaries are framework-authored text about the child, so they
    # must speak in third person, not as the sub-agent.
    assert result["summary"].startswith("The background sub-agent")
    assert "I have not" not in result["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_sub_agent_progress", "message_sub_agent"])
async def test_sub_agent_message_tools_reject_plain_tool_async_jobs(monkeypatch, tool_name):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": canonical_test_user_id("user_1"),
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
            if tool_name == "get_sub_agent_progress":
                await background_sub_agents.get_sub_agent_progress("task_tool", runtime=_runtime())
            else:
                await background_sub_agents.message_sub_agent("task_tool", "Any update?", runtime=_runtime())
    finally:
        clear_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_sub_agent_progress", "message_sub_agent"])
async def test_sub_agent_message_tools_reject_cross_conversation_jobs(monkeypatch, tool_name):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": canonical_test_user_id("user_1"),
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
            if tool_name == "get_sub_agent_progress":
                await background_sub_agents.get_sub_agent_progress("task_1", runtime=_runtime())
            else:
                await background_sub_agents.message_sub_agent("task_1", "Any update?", runtime=_runtime())
    finally:
        clear_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_sub_agent_progress", "message_sub_agent"])
async def test_sub_agent_message_tools_reject_cross_agent_jobs(monkeypatch, tool_name):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": canonical_test_user_id("user_1"),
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
            if tool_name == "get_sub_agent_progress":
                await background_sub_agents.get_sub_agent_progress("task_1", runtime=_runtime())
            else:
                await background_sub_agents.message_sub_agent("task_1", "Any update?", runtime=_runtime())
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_message_sub_agent_persists_parent_message_metadata(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    created_parts = []

    async def _get_status(_task_id: str):
        return {
            "status": "processing",
            "created_by_user_id": canonical_test_user_id("user_1"),
            "metadata": {
                "operation": "sub_agent_async",
                "config": {
                    "agent_id": "parent_agent",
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
            runtime=_runtime(),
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


def _runnable_task(*, task_id: str, tool_name: str | None = None) -> dict[str, str]:
    task = {"task_id": task_id}
    if tool_name is not None:
        task["tool_name"] = tool_name
    return task


@pytest.mark.asyncio
async def test_message_sub_agent_not_found_lists_runnable_task_ids(monkeypatch):
    """REGRESSION (Datadog: ``Background task not found: Research Agent``): a lookup
    miss on a display label must fail loudly with the exact set of runnable task_ids
    from the authoritative catalog — no fuzzy match, no invented id. The error
    contract must carry ``error_type='VALIDATION_ERROR'`` and structured
    ``details.available_tasks`` so an agent can self-correct on the next call."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return None

    queued_row = _runnable_task(task_id="sub_agent_call_queued", tool_name="ResearchAgent")
    processing_row = _runnable_task(task_id="sub_agent_call_processing", tool_name="AnalystAgent")

    async def _list_runnable_tasks(*, user_id, tenant_id, conversation_id, agent_id, limit):
        assert user_id == canonical_test_user_id("user_1")
        assert tenant_id == "tenant_1"
        assert conversation_id == "conv_1"
        assert agent_id == "parent_agent"
        assert limit == 5
        return [queued_row, processing_row], 2

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "list_runnable_sub_agent_jobs", _list_runnable_tasks)

    try:
        with pytest.raises(ToolError) as excinfo:
            await background_sub_agents.message_sub_agent(
                "Research Agent",
                "Any update?",
                mode="send",
                runtime=_runtime(),
            )
    finally:
        clear_context()

    error = excinfo.value
    assert error.error_type == "VALIDATION_ERROR"
    assert error.tool_name == "message_sub_agent"
    # The rejected label is quoted so the agent sees exactly what it passed.
    assert "'Research Agent'" in error.message
    # Both runnable task ids are surfaced, each paired with the delegating tool name
    # so the agent can map "Research Agent" -> the actual id without a fuzzy match.
    assert "sub_agent_call_queued (ResearchAgent)" in error.message
    assert "sub_agent_call_processing (AnalystAgent)" in error.message
    assert "not a display label" in error.message
    assert "showing all" in error.message
    assert error.details == {
        "requested_task_id": "Research Agent",
        "available_tasks": [
            {"task_id": "sub_agent_call_processing", "tool_name": "AnalystAgent"},
            {"task_id": "sub_agent_call_queued", "tool_name": "ResearchAgent"},
        ],
        "available_tasks_total": 2,
        "available_tasks_truncated": False,
    }
    serialized_details = error.to_error_info().details
    assert isinstance(serialized_details["available_tasks"], list)


@pytest.mark.asyncio
async def test_message_sub_agent_not_found_reports_truncated_runnable_catalog(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return None

    async def _list_runnable_tasks(**_kwargs):
        return [_runnable_task(task_id="sub_agent_recent", tool_name="ResearchAgent")], 11

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "list_runnable_sub_agent_jobs", _list_runnable_tasks)

    try:
        with pytest.raises(ToolError) as excinfo:
            await background_sub_agents.message_sub_agent(
                "Research Agent", "Any update?", mode="send", runtime=_runtime()
            )
    finally:
        clear_context()

    error = excinfo.value
    assert "showing 1 of 11" in error.message
    assert error.details["available_tasks"] == [
        {"task_id": "sub_agent_recent", "tool_name": "ResearchAgent"},
    ]
    assert error.details["available_tasks_total"] == 11
    assert error.details["available_tasks_truncated"] is True


@pytest.mark.asyncio
async def test_message_sub_agent_not_found_scopes_runnable_list_to_current_agent(monkeypatch):
    """The runnable catalog query receives the runtime principal and conversation scope."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return None

    mine = _runnable_task(task_id="sub_agent_mine", tool_name="ResearchAgent")
    runtime = build_tool_runtime_context(
        call_id="tool_call_1",
        conversation_id="runtime_conv_1",
        user_id=canonical_test_user_id("runtime_user"),
        tenant_id="runtime_tenant",
        agent_id="runtime_parent_agent",
    )

    async def _list_runnable_tasks(*, user_id, tenant_id, conversation_id, agent_id, limit):
        assert user_id == canonical_test_user_id("runtime_user")
        assert tenant_id == "runtime_tenant"
        assert conversation_id == "runtime_conv_1"
        assert agent_id == "runtime_parent_agent"
        assert limit == 5
        return [mine], 1

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "list_runnable_sub_agent_jobs", _list_runnable_tasks)

    try:
        with pytest.raises(ToolError) as excinfo:
            await background_sub_agents.message_sub_agent("Research Agent", "Any update?", mode="send", runtime=runtime)
    finally:
        clear_context()

    assert excinfo.value.details["available_tasks"] == [
        {"task_id": "sub_agent_mine", "tool_name": "ResearchAgent"},
    ]
    assert excinfo.value.details["available_tasks_total"] == 1
    assert excinfo.value.details["available_tasks_truncated"] is False


@pytest.mark.asyncio
async def test_message_sub_agent_not_found_fails_closed_without_runtime_identity(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    list_runnable_tasks = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(background_sub_agents, "get_status", AsyncMock(return_value=None))
    monkeypatch.setattr(background_sub_agents, "list_runnable_sub_agent_jobs", list_runnable_tasks)
    runtime = ToolRuntimeContext(
        execution=ToolExecutionContext(call_id="tool_call_1"),
        conversation=ToolConversationContext(conversation_id="conv_1"),
    )

    try:
        with pytest.raises(ToolError):
            await background_sub_agents.message_sub_agent("Research Agent", "Any update?", mode="send", runtime=runtime)
    finally:
        clear_context()

    list_runnable_tasks.assert_not_awaited()


@pytest.mark.asyncio
async def test_message_sub_agent_not_found_when_no_runnable_tasks(monkeypatch):
    """When the parent has no runnable sub-agents in the conversation, the error
    still fails loudly with ``VALIDATION_ERROR`` and an empty ``available_tasks``
    list — no fabricated fallback and no silent no-op."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id: str):
        return None

    async def _list_runnable_tasks(**_kwargs):
        return [], 0

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "list_runnable_sub_agent_jobs", _list_runnable_tasks)

    try:
        with pytest.raises(ToolError) as excinfo:
            await background_sub_agents.message_sub_agent(
                "Research Agent", "Any update?", mode="send", runtime=_runtime()
            )
    finally:
        clear_context()

    error = excinfo.value
    assert error.error_type == "VALIDATION_ERROR"
    assert "No runnable sub-agent tasks" in error.message
    assert error.details == {
        "requested_task_id": "Research Agent",
        "available_tasks": [],
        "available_tasks_total": 0,
        "available_tasks_truncated": False,
    }


def _sub_agent_job(
    *, status="processing", agent_id="parent_agent", conversation_id="conv_1", tool_call_id="sub_call_1"
):
    """A real sub-agent job row.

    ``agent_id`` is the PARENT that delegated the work (this is what
    ``tool_executor._dispatch_non_blocking`` stores as ``config.agent_id``). The
    running child's own agent id is different — see ``_CHILD_AGENT_ID`` — so the
    child→parent path must NOT require agent-id equality.
    """
    return {
        "status": status,
        "created_by_user_id": canonical_test_user_id("user_1"),
        "metadata": {
            "operation": "sub_agent_async",
            "config": {
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "tool_call_id": tool_call_id,
                "root_call_id": "root_1",
                "tool_name": "ResearchAgent",
            },
        },
    }


# The production reality: a running sub-agent calls message_parent with its OWN
# agent id in context, which is NOT the parent agent id stored on the job.
_CHILD_AGENT_ID = "research_sub_agent"
_PARENT_AGENT_ID = "parent_agent"

# The framework injects a tool's hidden kwargs as ``call_id`` = the tool call's
# OWN id and ``parent_call_id`` = the *calling agent's* execution call_id. So when
# the running ResearchAgent sub-agent (execution call_id ``sub_call_1``) invokes
# message_parent, the message_parent tool call gets its own distinct id while the
# sub-agent's execution id arrives as ``parent_call_id``. The two ALWAYS diverge
# in production; tests must reproduce that, not pass ``call_id == sub_call_1``.
_CHILD_EXEC_CALL_ID = "sub_call_1"
_MESSAGE_PARENT_TOOL_CALL_ID = "msgparent_toolcall_xyz"


def _message_parent_runtime_kwargs() -> dict[str, ToolRuntimeContext]:
    """Runtime context as the framework injects it for a sub-agent-invoked tool."""
    return {
        "runtime": build_tool_runtime_context(
            call_id=_MESSAGE_PARENT_TOOL_CALL_ID,
            parent_call_id=_CHILD_EXEC_CALL_ID,
            conversation_id="conv_1",
            root_call_id="root_1",
        )
    }


class _InMemoryPartStore:
    """A minimal in-memory conversation_parts backend.

    Backs the REAL ConversationService / ExecutionService code paths so the
    parent↔child channel round-trips through actual persistence + scoped polling
    logic (seq reservation, parent_call_id scoping, min_seq filtering) without a
    real Postgres. Used to prove the decoupled send_and_wait handshake and the
    no-timeline-leak contract against genuinely persisted rows.
    """

    def __init__(self):
        self._parts: list[Any] = []
        self._seq = 0
        self.outbox_payloads: list[tuple[str, dict[str, Any]]] = []
        self.async_session_factory = lambda: _InMemorySession()

    async def reserve_conversation_part_seq_block(self, _conversation_id, size, **_kwargs):
        start = self._seq + 1
        self._seq += size
        return start

    async def create_conversation_part(self, part, **_kwargs):
        self._seq = max(self._seq, part.seq)
        self._parts.append(part)
        return part

    async def get_conversation_part(self, part_id, **_kwargs):
        for part in self._parts:
            if part.id == part_id:
                return part
        return None

    async def update_conversation_part(self, part_id, updates, **_kwargs):
        for part in self._parts:
            if part.id == part_id:
                for key, value in updates.items():
                    setattr(part, key, value)
                return part
        return None

    async def get_pending_injections(self, conversation_id, parent_call_id, exclude_part_ids=None):
        excluded = exclude_part_ids or set()
        pending = []
        for part in self._parts:
            metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
            if (
                part.conversation_id == conversation_id
                and part.parent_call_id == parent_call_id
                and part.part_type == "user"
                and metadata.get("injected") is True
                and metadata.get("reply_consumed_inline") is not True
                and part.id not in excluded
            ):
                pending.append(part)
        return sorted(pending, key=lambda p: p.seq)

    async def get_conversation_parts(
        self,
        conversation_id,
        parent_call_id="__unset__",
        limit=None,
        offset=0,
        min_seq=None,
        part_type=None,
        part_types=None,
        root_call_id=None,
        extra_metadata_contains=None,
        include_replaced=False,
        omit_summarized_tool_output=False,  # noqa: ARG002
        *,
        hydrate_trace_payloads=True,
    ):
        rows = [p for p in self._parts if p.conversation_id == conversation_id]
        if parent_call_id != "__unset__":
            rows = [p for p in rows if p.parent_call_id == parent_call_id]
        if min_seq is not None:
            rows = [p for p in rows if p.seq > min_seq]
        if part_type is not None:
            rows = [p for p in rows if p.part_type == part_type]
        if part_types is not None:
            rows = [p for p in rows if p.part_type in part_types]
        if extra_metadata_contains is not None:
            rows = [
                p
                for p in rows
                if all((p.extra_metadata or {}).get(key) == value for key, value in extra_metadata_contains.items())
            ]
        return sorted(rows, key=lambda p: p.seq)

    async def get_agent(self, _agent_id):
        return SimpleNamespace(name="MainAgent")


def _bind_in_memory_db(monkeypatch, store: _InMemoryPartStore) -> None:
    async def _get_db():
        return store

    monkeypatch.setattr("framework.services.conversation_service.get_database", _get_db)
    monkeypatch.setattr("framework.services.execution_service.get_database", _get_db)
    monkeypatch.setattr("framework.database.connection.get_database", _get_db)

    async def _enqueue_outbox_in_session(_session, handler_name, payload):
        store.outbox_payloads.append((handler_name, payload))
        return f"outbox_{len(store.outbox_payloads)}"

    def _schedule_outbox_apply(_outbox_id, _handler_name, payload):
        from framework.batch.processor import wake_parent_with_child_message
        from framework.utils.async_tasks import fire_and_forget

        wake_payload = {key: value for key, value in payload.items() if key != "user_id"}
        fire_and_forget(
            wake_parent_with_child_message(**wake_payload),
            description=f"test child→parent wake {payload['job_id']}",
        )

    monkeypatch.setattr(
        "framework.services.outbox_service.enqueue_outbox_in_session",
        _enqueue_outbox_in_session,
    )
    monkeypatch.setattr(
        "framework.services.outbox_service.schedule_outbox_apply",
        _schedule_outbox_apply,
    )


class _InMemorySession:
    def begin_nested(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):
        return False

    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_message_parent_child_caller_is_not_job_owner_agent(monkeypatch):
    """REGRESSION (finding A): the running child's agent id is NOT the parent agent
    id stored on the job. The child proves ownership by deriving the job id from
    its own call_id, so the child→parent path must succeed without agent-id
    equality. Before the fix this raised PermissionError → ToolError."""
    # Context agent id is the CHILD's id, while the job's config.agent_id is the
    # PARENT — the exact production mismatch the old code rejected.
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    wakes = []
    woken = asyncio.Event()

    async def _get_status(_task_id):
        return _sub_agent_job(agent_id=_PARENT_AGENT_ID)

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        wakes.append(kwargs)
        woken.set()

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "First source reviewed.",
            mode="send_and_continue",
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["sent"] is True
    assert result["parent_wake_enqueued"] is True
    # Genuinely persisted in the child scope through real ConversationService code.
    child_parts = await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")
    assert len(child_parts) == 1
    assert child_parts[0].extra_metadata["message_kind"] == "child_agent_message"
    assert len(store.outbox_payloads) == 1
    handler_name, wake_payload = store.outbox_payloads[0]
    assert handler_name == "trigger_child_message_wake"
    assert wake_payload == {
        "user_id": canonical_test_user_id("user_1"),
        "job_id": background_sub_agents.sub_agent_async_job_id("conv_1", "sub_call_1"),
        "conversation_id": "conv_1",
        "sub_agent_name": "ResearchAgent",
        "child_call_id": "sub_call_1",
        "message": "First source reviewed.",
        "wants_reply": False,
        "seq": child_parts[0].seq,
    }
    await asyncio.wait_for(woken.wait(), timeout=1.0)
    assert wakes[0]["child_call_id"] == "sub_call_1"


@pytest.mark.asyncio
async def test_message_parent_persists_child_kb_scope_in_wake_outbox(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),)
        )
    )
    runtime = build_tool_runtime_context(
        call_id=_MESSAGE_PARENT_TOOL_CALL_ID,
        parent_call_id=_CHILD_EXEC_CALL_ID,
        conversation_id="conv_1",
        root_call_id="root_1",
        request_context=RuntimeContext(knowledge_base_scope=projection),
    )
    monkeypatch.setattr(background_sub_agents, "get_status", AsyncMock(return_value=_sub_agent_job()))
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", AsyncMock(return_value=1))
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", AsyncMock())

    try:
        await background_sub_agents.message_parent(
            "First source reviewed.",
            mode="send_and_continue",
            runtime=runtime,
        )
    finally:
        clear_context()

    assert store.outbox_payloads[0][1]["knowledge_base_scope"] == projection.to_payload()


@pytest.mark.asyncio
async def test_message_parent_resolves_scope_from_parent_call_id_not_call_id(monkeypatch):
    """REGRESSION (P0): the framework injects a sub-agent-invoked tool's hidden
    kwargs as ``call_id`` = the tool call's OWN id and ``parent_call_id`` = the
    sub-agent's execution call_id. message_parent must derive its job id and scope
    from ``parent_call_id`` (the sub-agent's exec id, which the run loop polls and
    the background job is keyed on), NOT ``call_id``.

    Driven through the REAL tool path (``Tool._execute_function_directly``) with a
    context whose ``call_id`` (the message_parent tool call) DIVERGES from
    ``parent_call_id`` (the sub-agent exec id) — exactly as production does. Before
    the fix message_parent read ``call_id``, so it looked up
    ``sub_agent_<msgparent_toolcall_xyz>`` (no such job) → get_status None →
    ToolError, and any persisted part landed under the wrong scope."""
    from framework.models.executable import ExecutionContext
    from framework.registry import tool_registry

    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    requested_job_ids: list[str] = []
    wakes: list[dict] = []
    woken = asyncio.Event()

    async def _get_status(task_id):
        requested_job_ids.append(task_id)
        # Only the job keyed on the sub-agent's exec id exists. A lookup keyed on
        # the message_parent tool call id (the pre-fix bug) returns None.
        if task_id == background_sub_agents.sub_agent_async_job_id("conv_1", _CHILD_EXEC_CALL_ID):
            return _sub_agent_job(tool_call_id=_CHILD_EXEC_CALL_ID, agent_id=_PARENT_AGENT_ID)
        return None

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        wakes.append(kwargs)
        woken.set()

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    tool = tool_registry.get_tool("message_parent")
    assert tool is not None
    # call_id = the message_parent tool call's OWN id; parent_call_id = the
    # sub-agent execution id. The framework wires these via _execute_function_directly.
    context = ExecutionContext(
        call_id=_MESSAGE_PARENT_TOOL_CALL_ID,
        parent_call_id=_CHILD_EXEC_CALL_ID,
        root_call_id="root_1",
        conversation_id="conv_1",
        user_id=canonical_test_user_id("user_1"),
    )

    try:
        result = await tool._execute_function_directly(
            {"message": "First source reviewed.", "mode": "send_and_continue"},
            context,
            build_tool_runtime_context(
                call_id=_MESSAGE_PARENT_TOOL_CALL_ID,
                parent_call_id=_CHILD_EXEC_CALL_ID,
                root_call_id="root_1",
                conversation_id="conv_1",
                user_id=canonical_test_user_id("user_1"),
            ),
        )
    finally:
        clear_context()

    assert result["sent"] is True
    assert result["task_id"] == background_sub_agents.sub_agent_async_job_id("conv_1", _CHILD_EXEC_CALL_ID)
    # The job was resolved from parent_call_id, never from the tool call id.
    assert background_sub_agents.sub_agent_async_job_id("conv_1", _CHILD_EXEC_CALL_ID) in requested_job_ids
    assert background_sub_agents.sub_agent_async_job_id("conv_1", _MESSAGE_PARENT_TOOL_CALL_ID) not in requested_job_ids
    # Persisted + woken under the sub-agent's exec scope, not the tool call id.
    child_parts = await store.get_conversation_parts("conv_1", parent_call_id=_CHILD_EXEC_CALL_ID)
    assert len(child_parts) == 1
    assert child_parts[0].call_id == _CHILD_EXEC_CALL_ID
    assert await store.get_conversation_parts("conv_1", parent_call_id=_MESSAGE_PARENT_TOOL_CALL_ID) == []
    await asyncio.wait_for(woken.wait(), timeout=1.0)
    assert wakes[0]["child_call_id"] == _CHILD_EXEC_CALL_ID


@pytest.mark.asyncio
async def test_message_sub_agent_keeps_strict_agent_id_check(monkeypatch):
    """The parent-side tool (MainAgent caller) MUST keep the strict agent-id check:
    a caller whose agent id is not the job's config.agent_id is rejected. This
    guards against the finding-A fix accidentally weakening the parent direction."""
    # Caller agent id differs from the job's config.agent_id on the parent path.
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="some_other_agent"
    )

    async def _get_status(_task_id):
        return _sub_agent_job(agent_id=_PARENT_AGENT_ID)

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)

    try:
        with pytest.raises(ToolError, match="current agent"):
            await background_sub_agents.message_sub_agent("task_1", "Any update?", mode="send", runtime=_runtime())
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_message_parent_send_and_continue_round_trips_real_persistence(monkeypatch):
    """Child→parent send_and_continue persists in the child scope via REAL
    ConversationService code, wakes the parent fire-and-forget, and returns
    immediately so the child keeps running."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    wakes = []
    woken = asyncio.Event()

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        wakes.append(kwargs)
        woken.set()

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "First source reviewed.",
            mode="send_and_continue",
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["sent"] is True
    assert result["mode"] == "send_and_continue"
    assert result["parent_wake_enqueued"] is True
    assert result["task_id"] == background_sub_agents.sub_agent_async_job_id("conv_1", "sub_call_1")
    # Displayed message persists in the CHILD scope so it nests in the container.
    child_parts = await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")
    assert len(child_parts) == 1
    part = child_parts[0]
    assert part.call_id == "sub_call_1"
    assert part.extra_metadata["message_kind"] == "child_agent_message"
    assert part.extra_metadata["message_direction"] == "to_parent"
    # Nothing leaks to the root timeline (parent_call_id None).
    root_parts = await store.get_conversation_parts("conv_1", parent_call_id=None)
    assert root_parts == []
    # send_and_continue wakes the parent fire-and-forget; the child returned
    # without blocking on the parent turn, but the wake still fires.
    await asyncio.wait_for(woken.wait(), timeout=1.0)
    assert len(wakes) == 1
    assert wakes[0]["wants_reply"] is False
    assert wakes[0]["child_call_id"] == "sub_call_1"


@pytest.mark.asyncio
async def test_message_parent_remains_successful_when_inline_wake_scheduling_fails(monkeypatch):
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant_1",
        user_id=canonical_test_user_id("user_1"),
        agent_id=_CHILD_AGENT_ID,
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        return 1

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)

    def _fail_schedule(*_args, **_kwargs):
        raise RuntimeError("scheduler unavailable")

    monkeypatch.setattr(
        "framework.services.outbox_service.schedule_outbox_apply",
        _fail_schedule,
    )

    try:
        result = await background_sub_agents.message_parent(
            "Durably notify the parent.",
            mode="send_and_continue",
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["sent"] is True
    assert result["parent_wake_enqueued"] is True
    assert len(store.outbox_payloads) == 1
    assert len(await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")) == 1


@pytest.mark.asyncio
async def test_message_parent_send_and_wait_decoupled_round_trip_no_deadlock(monkeypatch):
    """REGRESSION (findings B+C deadlock): send_and_wait must NOT await the wake.

    The woken parent turn runs CONCURRENTLY and answers via the REAL
    message_sub_agent tool (which writes the injected parent reply into the
    child's own scope). The real message_parent poller (_wait_for_scoped_reply
    over real persisted parts) then observes it.

    To prove the child does NOT await the wake, the wake here posts the parent
    reply and then HANGS FOREVER (modeling a long/blocking parent turn — e.g. a
    parent that itself calls message_sub_agent(send_and_wait), or any turn that
    outlives the child's reply). With the decoupled fire-and-forget fix the child
    observes the reply concurrently and returns. If the child awaited the wake
    (old behavior), it would be stuck inside the never-returning wake and
    asyncio.wait_for would time out — the test fails loudly instead of the suite
    hanging. The wake task carries its own copy of the context vars, so setting
    the parent agent id here does not disturb the child's context.
    """
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        set_full_context_fixture(
            bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_PARENT_AGENT_ID
        )
        await background_sub_agents.message_sub_agent(
            kwargs["job_id"],
            "Yes — prioritize churn risk.",
            mode="send",
            runtime=_runtime(),
        )
        # Model a parent turn that does not return before the child needs its
        # reply. Awaiting this wake (the old behavior) would deadlock the child.
        await asyncio.Event().wait()

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    try:
        result = await asyncio.wait_for(
            background_sub_agents.message_parent(
                "Should I prioritize churn risk?",
                mode="send_and_wait",
                timeout_seconds=5.0,
                **_message_parent_runtime_kwargs(),
            ),
            timeout=5.0,
        )
    finally:
        clear_context()

    assert result["reply_ready"] is True
    assert result["reply"]["content"] == "Yes — prioritize churn risk."
    # The reply landed as an injected parent_agent_message in the CHILD's scope.
    injected = [
        p
        for p in await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")
        if p.extra_metadata.get("message_kind") == "parent_agent_message"
    ]
    assert len(injected) == 1


@pytest.mark.asyncio
async def test_message_parent_send_and_wait_reply_delivered_exactly_once(monkeypatch):
    """REGRESSION (double-delivery): a send_and_wait parent reply is consumed
    INLINE as the tool result AND is an injected user part in the child's scope.
    Without marking it consumed, the child's next turn-boundary injection sweep
    (get_pending_injections) re-delivers the same reply — the LLM sees it twice.

    Drive the real round-trip over the in-memory store, then assert the reply is
    returned inline once and that get_pending_injections in the child scope no
    longer yields it (so it cannot be appended a second time)."""
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        set_full_context_fixture(
            bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_PARENT_AGENT_ID
        )
        await background_sub_agents.message_sub_agent(
            kwargs["job_id"],
            "Yes — prioritize churn risk.",
            mode="send",
            runtime=_runtime(),
        )

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    try:
        result = await asyncio.wait_for(
            background_sub_agents.message_parent(
                "Should I prioritize churn risk?",
                mode="send_and_wait",
                timeout_seconds=5.0,
                **_message_parent_runtime_kwargs(),
            ),
            timeout=5.0,
        )
    finally:
        clear_context()

    # Delivered inline as the tool result.
    assert result["reply_ready"] is True
    assert result["reply"]["content"] == "Yes — prioritize churn risk."

    from framework.services.conversation_service import ConversationService

    # The reply part still exists and is still tagged injected/parent_agent_message
    # (timeline + history rendering rely on that), but is now marked consumed.
    injected = [
        p
        for p in await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")
        if p.extra_metadata.get("message_kind") == "parent_agent_message"
    ]
    assert len(injected) == 1
    assert injected[0].extra_metadata["injected"] is True
    assert injected[0].extra_metadata["reply_consumed_inline"] is True

    # The child's next turn-boundary injection sweep must NOT re-deliver it.
    pending = await ConversationService.get_pending_injections(
        conversation_id="conv_1",
        parent_call_id="sub_call_1",
    )
    assert pending == []


@pytest.mark.asyncio
async def test_message_parent_aggregate_reject_does_not_burn_per_child_counter(monkeypatch):
    """REGRESSION (counter burn): the per-child wake counter must NOT be
    incremented when the conversation-aggregate gate rejects the message. The
    aggregate gate is checked first, so a child whose message is dropped for
    aggregate-budget reasons keeps its full per-child budget intact."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    per_child_increments = 0

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr_child(_job_id):
        nonlocal per_child_increments
        per_child_increments += 1
        return per_child_increments

    async def _incr_conversation(*, tenant_id, conversation_id):
        # Already over the aggregate budget.
        return background_sub_agents.conversation_wake_budget() + 1

    async def _wake(**_kwargs):
        raise AssertionError("parent must not be woken once the aggregate budget is exhausted")

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr_child)
    monkeypatch.setattr(background_sub_agents, "increment_conversation_wake_count", _incr_conversation)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "Another update.",
            mode="send_and_continue",
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["sent"] is False
    assert "aggregate" in result["note"]
    # The per-child counter was never touched — its budget is preserved.
    assert per_child_increments == 0
    assert await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1") == []


@pytest.mark.asyncio
async def test_woken_parent_calls_message_sub_agent_no_hang(monkeypatch):
    """REGRESSION (finding C deadlock variant): a woken parent that calls
    message_sub_agent while the child waits must NOT hang. With the wake
    fired-and-forget the two run concurrently over the scoped injection channel;
    bounded by wait_for so a re-armed deadlock fails instead of hanging.

    This is the same handshake as the decoupled round-trip but asserts the
    no-hang property directly: the child returns a real reply within the bound.
    """
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    parent_called = asyncio.Event()

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        set_full_context_fixture(
            bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_PARENT_AGENT_ID
        )
        await background_sub_agents.message_sub_agent(
            kwargs["job_id"], "Acknowledged.", mode="send", runtime=_runtime()
        )
        parent_called.set()
        # The woken parent turn outlives the child's wait; awaiting it (old
        # behavior) would hang the child.
        await asyncio.Event().wait()

    async def _get_status(_task_id):
        return _sub_agent_job()

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    try:
        result = await asyncio.wait_for(
            background_sub_agents.message_parent(
                "Heads up.",
                mode="send_and_wait",
                timeout_seconds=5.0,
                **_message_parent_runtime_kwargs(),
            ),
            timeout=5.0,
        )
    finally:
        clear_context()

    await asyncio.wait_for(parent_called.wait(), timeout=1.0)
    assert result["reply_ready"] is True
    assert result["reply"]["content"] == "Acknowledged."


@pytest.mark.asyncio
async def test_message_parent_persists_child_scope_and_root_wake_seed(monkeypatch):
    """The displayed message is child-scoped (never in the root timeline); the wake
    seed is a root-scope ui_hidden user part written by trigger_agent_follow_up."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    seed_calls = {}

    async def _trigger_agent_follow_up(**kwargs):
        seed_calls.update(kwargs)
        return AgentFollowUpResult(seed_part_id=kwargs["seed_part_id"], skipped=False)

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    from framework.batch.processor import wake_parent_with_child_message

    await wake_parent_with_child_message(
        job_id=background_sub_agents.sub_agent_async_job_id("conv_1", "sub_call_1"),
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="sub_call_1",
        message="Heads up: the account is churning.",
        wants_reply=False,
        seq=50,
    )

    # Wake seed is root-scope (trigger_agent_follow_up writes parent_call_id=None,
    # ui_hidden=True) and uses a distinct id so it never collides with the
    # completion seed msg_bg_{job_id}.
    assert (
        seed_calls["seed_part_id"]
        == f"msg_childmsg_{background_sub_agents.sub_agent_async_job_id('conv_1', 'sub_call_1')}_50"
    )
    assert seed_calls["seed_part_id"] != "msg_bg_sub_agent_sub_call_1"
    assert seed_calls["trigger_type"] == "background_sub_agent_message"
    assert "ResearchAgent" in seed_calls["prompt"]
    assert "Heads up: the account is churning." in seed_calls["prompt"]
    assert seed_calls["extra_metadata"]["child_call_id"] == "sub_call_1"
    # Finding F: the interim wake seed is FULLY hidden — no timeline event chip.
    assert seed_calls["extra_metadata"]["fully_hidden"] is True
    assert seed_calls["run_on_incomplete_duplicate_seed"] is True
    # Finding B/C: the woken parent gets its full toolset (selected_tools omitted
    # ⇒ full set) so it can actually reply via message_sub_agent etc.
    assert "selected_tools" not in seed_calls["run_kwargs"]
    assert seed_calls["run_kwargs"]["enable_reflection"] is False


@pytest.mark.asyncio
async def test_wake_parent_surfaces_a_failed_follow_up_for_durable_retry(monkeypatch):
    async def _trigger_agent_follow_up(**kwargs):
        return AgentFollowUpResult(
            seed_part_id=kwargs["seed_part_id"],
            skipped=False,
            error={"error_message": "parent model failed"},
        )

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    from framework.batch.processor import wake_parent_with_child_message

    with pytest.raises(RuntimeError, match="parent model failed"):
        await wake_parent_with_child_message(
            job_id=background_sub_agents.sub_agent_async_job_id("conv_1", "sub_call_1"),
            conversation_id="conv_1",
            sub_agent_name="ResearchAgent",
            child_call_id="sub_call_1",
            message="Need a decision.",
            wants_reply=True,
            seq=51,
        )


@pytest.mark.asyncio
async def test_message_parent_over_budget_persists_nothing(monkeypatch):
    """REGRESSION (finding E): past the wake budget the message must NOT be
    persisted. The old code persisted before checking the budget, so a looping
    child kept appending parts and burning seq blocks unbounded. The budget is
    now checked BEFORE persistence: over budget, nothing new is written and the
    parent is not woken."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        return background_sub_agents._CHILD_MESSAGE_WAKE_BUDGET + 1

    async def _wake(**_kwargs):
        raise AssertionError("parent must not be woken past the budget")

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "Another update.",
            mode="send_and_continue",
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["sent"] is False
    assert result["parent_wake_enqueued"] is False
    assert "budget" in result["note"]
    # Nothing persisted in any scope (the over-budget message is dropped, not appended).
    assert await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1") == []
    assert await store.get_conversation_parts("conv_1", parent_call_id=None) == []


@pytest.mark.asyncio
async def test_message_parent_within_budget_persists(monkeypatch):
    """A within-budget message IS persisted (no silent drop) — complements the
    over-budget drop test so finding E's fix doesn't drop legitimate messages."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        return background_sub_agents._CHILD_MESSAGE_WAKE_BUDGET  # exactly at the cap, still allowed

    async def _wake(**_kwargs):
        return None

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "Within budget.",
            mode="send_and_continue",
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["sent"] is True
    assert len(await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")) == 1


def test_matches_reply_part_skips_child_agent_message():
    """REGRESSION (M1): a parent doing message_sub_agent(send_and_wait) waits on the
    sub-agent's next turn reply (agent_text). The sub-agent's OWN message_parent
    interim message is also persisted as agent_text in the same scope, tagged
    ``message_kind == 'child_agent_message'`` — it must NOT be matched as the reply,
    or the parent picks up the child's proactive message instead of its answer."""
    child_message = _part(
        AGENT_TEXT_PART_TYPE,
        "Heads up: the account is churning.",
        extra_metadata={"message_kind": "child_agent_message", "message_direction": "to_parent"},
    )
    genuine_reply = _part(AGENT_TEXT_PART_TYPE, "Done — here is the summary.")

    assert background_sub_agents._matches_reply_part(child_message) is False
    assert background_sub_agents._matches_reply_part(genuine_reply) is True


@pytest.mark.asyncio
async def test_message_sub_agent_send_and_wait_ignores_child_interim_message(monkeypatch):
    """REGRESSION (M1, end-to-end): the parent's send_and_wait poller skips a
    child_agent_message part in the scope and only returns a genuine sub-agent
    agent_text reply. Both are persisted in the same scope through the real
    ConversationService/_wait_for_scoped_reply code."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_PARENT_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job()

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)

    from framework.services.execution_service import ExecutionService

    # After the parent message is injected, the child writes (in order) its own
    # proactive interim message and then its genuine reply — both agent_text in
    # the same scope, newer than the parent injection. The poller must skip the
    # interim child_agent_message and return only the genuine reply. Seeded once
    # on the first poll so both land with seqs above the parent injection.
    real_get_parts = store.get_conversation_parts
    seeded = False

    async def _get_parts_with_seed(*args, **kwargs):
        nonlocal seeded
        if not seeded:
            seeded = True
            await background_sub_agents._persist_child_message_in_scope(
                conversation_id="conv_1",
                child_call_id="sub_call_1",
                root_call_id="root_1",
                sub_agent_name="ResearchAgent",
                message="Heads up: still working.",
                mode="send_and_continue",
                seq=await store.reserve_conversation_part_seq_block("conv_1", 1),
                session=_InMemorySession(),
            )
            reply_seq = await store.reserve_conversation_part_seq_block("conv_1", 1)
            await ExecutionService.record_agent_text_segment(
                conversation_id="conv_1",
                call_id="sub_call_1",
                parent_call_id="sub_call_1",
                root_call_id="root_1",
                content="Done — here is the summary.",
                seq=reply_seq,
                status="completed",
            )
        return await real_get_parts(*args, **kwargs)

    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        _get_parts_with_seed,
    )

    try:
        result = await asyncio.wait_for(
            background_sub_agents.message_sub_agent(
                "task_1",
                "Please summarize.",
                mode="send_and_wait",
                timeout_seconds=5.0,
                runtime=_runtime(),
            ),
            timeout=5.0,
        )
    finally:
        clear_context()

    assert result["reply_ready"] is True
    assert result["reply"]["content"] == "Done — here is the summary."


def test_matches_parent_reply_isolates_sibling_children():
    """Sibling isolation: the parent-reply matcher only accepts injected
    parent_agent_message parts; a sibling child's own text never matches, and the
    waiter only ever reads parts scoped to scope_call_id."""
    parent_reply = _part(
        "user",
        "Reply from parent.",
        extra_metadata={"message_kind": "parent_agent_message", "injected": True},
    )
    sibling_text = _part(AGENT_TEXT_PART_TYPE, "Sibling child B working.")
    unrelated_user = _part("user", "A normal user turn.", extra_metadata={})

    assert background_sub_agents._matches_parent_reply_part(parent_reply) is True
    assert background_sub_agents._matches_parent_reply_part(sibling_text) is False
    assert background_sub_agents._matches_parent_reply_part(unrelated_user) is False


@pytest.mark.asyncio
async def test_message_parent_requires_child_execution_call_id():
    """The child tool refuses to run outside a sub-agent execution: without the
    injected ``parent_call_id`` (the sub-agent's execution call_id) there is no
    scope to resolve, so it errors loudly. A bare ``call_id`` is the tool call's
    own id and is not enough."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    try:
        with pytest.raises(ToolError, match="inside a running sub-agent"):
            await background_sub_agents.message_parent(
                "Hi",
                mode="send_and_continue",
                runtime=build_tool_runtime_context(
                    call_id=_MESSAGE_PARENT_TOOL_CALL_ID,
                    conversation_id="conv_1",
                ),
            )
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_stop_sub_agent_cancels_running_child(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    cancelled = {}

    async def _get_status(_task_id):
        return _sub_agent_job(status="processing")

    async def _cancel_call(call_id, *, tenant=None, user_id=None):
        cancelled["call_id"] = call_id
        cancelled["tenant"] = tenant
        cancelled["user_id"] = user_id
        return True

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "cancel_call", _cancel_call)

    try:
        result = await background_sub_agents.stop_sub_agent("task_1", runtime=_runtime())
    finally:
        clear_context()

    assert result["stopped"] is True
    assert result["status"] == "cancellation_requested"
    assert cancelled["call_id"] == "task_1"
    assert cancelled["tenant"] == "tenant_1"
    assert cancelled["user_id"] == canonical_test_user_id("user_1")


@pytest.mark.asyncio
async def test_stop_sub_agent_marks_queued_child_cancelled(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )
    marked = {}

    async def _get_status(_task_id):
        return _sub_agent_job(status="queued")

    async def _mark_cancelled(task_id, reason=None):
        marked["task_id"] = task_id
        marked["reason"] = reason
        return True

    async def _cancel_call(*_args, **_kwargs):
        raise AssertionError("queued cancel must not touch the cancellation token")

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "mark_cancelled", _mark_cancelled)
    monkeypatch.setattr(background_sub_agents, "cancel_call", _cancel_call)

    try:
        result = await background_sub_agents.stop_sub_agent("task_1", runtime=_runtime())
    finally:
        clear_context()

    assert result["stopped"] is True
    assert result["status"] == "cancelled"
    assert marked["task_id"] == "task_1"


@pytest.mark.asyncio
async def test_stop_sub_agent_rejects_terminal_child(monkeypatch):
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id="parent_agent"
    )

    async def _get_status(_task_id):
        return _sub_agent_job(status="completed")

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)

    try:
        result = await background_sub_agents.stop_sub_agent("task_1", runtime=_runtime())
    finally:
        clear_context()

    assert result["stopped"] is False
    assert result["status"] == "completed"


# ---------------------------------------------------------------------------
# Wake-lifecycle hardening: interim capacity, aggregate budget, signals.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interim_wake_semaphore_bounds_concurrent_parent_wakes(monkeypatch):
    """CAPACITY: the interim-wake semaphore caps how many parent-wake turns run at
    once. With the cap at 2, no more than 2 concurrent wake_parent_with_child_message
    parent turns run even when many fire together. Before the cap the interim wake
    ran as a bare fire-and-forget task with no ceiling (peak == N)."""
    from framework.batch import wake_throttle
    from framework.batch.processor import wake_parent_with_child_message

    wake_throttle._reset_for_testing()
    monkeypatch.setenv("INTERIM_WAKE_CONCURRENCY", "2")

    running = 0
    peak = 0
    release = asyncio.Event()

    admitted = asyncio.Event()

    async def _trigger_agent_follow_up(**_kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if running == 2:
            admitted.set()
        try:
            await release.wait()
        finally:
            running -= 1
        return AgentFollowUpResult(seed_part_id="seed", skipped=False)

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    # Capacity is independent of durable goal/scope loading. Keep this test's
    # admission barrier free of ambient database startup and network latency.
    monkeypatch.setattr(
        "framework.services.goal_follow_up_context.load_goal_follow_up_context", AsyncMock(return_value=None)
    )

    wakes = [
        asyncio.create_task(
            wake_parent_with_child_message(
                job_id=f"sub_agent_call_{i}",
                conversation_id=f"conv_{i}",
                sub_agent_name="ResearchAgent",
                child_call_id=f"call_{i}",
                message="Heads up.",
                wants_reply=False,
                seq=i,
            )
        )
        for i in range(6)
    ]
    try:
        await asyncio.wait_for(admitted.wait(), timeout=5.0)
        assert peak == 2, f"expected at most 2 concurrent interim wakes, saw peak {peak}"
        assert running == 2
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*wakes), timeout=2.0)
    assert peak == 2


@pytest.mark.asyncio
async def test_completion_follow_up_not_gated_by_interim_wake_cap(monkeypatch):
    """REGRESSION (F1 guard): a sub-agent COMPLETION follow-up runs inline,
    bounded only by the worker pool — it must NOT be gated by the interim-wake
    semaphore. With the interim cap fully saturated (all slots held), a completion
    follow-up still runs to completion promptly. A prior design routed completions
    through the same global wake semaphore, starving cross-tenant completions."""
    from framework.batch import wake_throttle
    from framework.batch.processor import _finalize_background_job

    wake_throttle._reset_for_testing()
    monkeypatch.setenv("INTERIM_WAKE_CONCURRENCY", "1")

    # Saturate the single interim slot and hold it for the whole test, modeling a
    # long-running interim parent-wake turn occupying the cap.
    held = asyncio.Event()

    async def _hold_interim_slot():
        async with wake_throttle.interim_wake_slot():
            await held.wait()

    hold_task = asyncio.create_task(_hold_interim_slot())
    await asyncio.sleep(0.01)  # let it acquire the only slot
    assert wake_throttle.interim_wake_slot().locked()

    completion_ran = asyncio.Event()
    events: list[tuple[str, Any]] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def commit(self):
            events.append(("commit", None))

        async def rollback(self):
            events.append(("rollback", None))

    session = _Session()

    async def _mark_terminal(_session, **kwargs):
        assert _session is session
        events.append(("mark_terminal", kwargs))
        return True

    async def _enqueue_outbox(_session, handler, payload):
        assert _session is session
        events.append(("enqueue_outbox", {"handler": handler, "payload": payload}))
        return "outbox_1"

    def _schedule_outbox(outbox_id, handler, payload):
        events.append(("schedule_outbox", {"outbox_id": outbox_id, "handler": handler, "payload": payload}))
        completion_ran.set()

    async def _complete_execution_part(**kwargs):
        events.append(("complete_execution_part", kwargs))
        return SimpleNamespace(id="sub_call_done__response")

    async def _clear_last_response_id(conversation_id):
        events.append(("clear_last_response_id", conversation_id))
        return None

    async def _notify(conversation_id):
        events.append(("notify", conversation_id))

    async def _get_database():
        class _DB:
            def async_session_factory(self):
                return session

            async def get_parts_by_call_id(self, _call_id):
                return []

        return _DB()

    monkeypatch.setattr(
        "framework.batch.processor.mark_async_job_terminal_in_session",
        _mark_terminal,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.complete_execution_part",
        _complete_execution_part,
    )
    monkeypatch.setattr("framework.batch.processor.enqueue_outbox_in_session", _enqueue_outbox)
    monkeypatch.setattr("framework.batch.processor.schedule_outbox_apply", _schedule_outbox)
    monkeypatch.setattr("framework.batch.processor.notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        _clear_last_response_id,
    )
    monkeypatch.setattr("framework.batch.processor.get_database", _get_database)

    try:
        await asyncio.wait_for(
            _finalize_background_job(
                ownership=make_batch_job_ownership("sub_agent_done"),
                role="sub-agent",
                tool_call_id="sub_call_done",
                tool_name="ResearchAgent",
                conversation_id="conv_done",
                success=True,
                background_result={"ok": True},
            ),
            timeout=2.0,
        )
        # The completion follow-up ran even though the interim slot stays held.
        assert completion_ran.is_set()
        assert wake_throttle.interim_wake_slot().locked()
        assert [event[0] for event in events] == [
            "mark_terminal",
            "complete_execution_part",
            "enqueue_outbox",
            "commit",
            "notify",
            "clear_last_response_id",
            "schedule_outbox",
        ]
        assert events[2][1]["payload"] == {
            "job_id": "sub_agent_done",
            "conversation_id": "conv_done",
            "role": "sub-agent",
            "tool_name": "ResearchAgent",
            "tool_call_id": "sub_call_done",
            "success": True,
            "result": {"ok": True},
            "trigger_type": "background_sub_agent",
            "trigger_display": "Background sub-agent completed",
        }
    finally:
        held.set()
        await asyncio.wait_for(hold_task, timeout=2.0)


@pytest.mark.asyncio
async def test_completion_follow_up_outbox_enqueue_failure_rolls_back_terminal_state(monkeypatch):
    from framework.batch.processor import _finalize_background_job

    events: list[tuple[str, Any]] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def commit(self):
            events.append(("commit", None))

        async def rollback(self):
            events.append(("rollback", None))

    session = _Session()

    async def _mark_terminal(_session, **kwargs):
        assert _session is session
        events.append(("mark_terminal", kwargs))
        return True

    async def _complete_execution_part(**kwargs):
        events.append(("complete_execution_part", kwargs))
        return SimpleNamespace(id="sub_call_done__response")

    async def _enqueue_outbox(*_args, **_kwargs):
        events.append(("enqueue_outbox", None))
        raise RuntimeError("outbox insert failed")

    async def _get_database():
        class _DB:
            def async_session_factory(self):
                return session

            async def get_parts_by_call_id(self, _call_id):
                return []

        return _DB()

    logged_errors: list[tuple[str, dict[str, Any]]] = []

    def _log_error(message, **kwargs):
        logged_errors.append((message, kwargs))

    monkeypatch.setattr(
        "framework.batch.processor.mark_async_job_terminal_in_session",
        _mark_terminal,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.complete_execution_part",
        _complete_execution_part,
    )
    monkeypatch.setattr("framework.batch.processor.enqueue_outbox_in_session", _enqueue_outbox)
    monkeypatch.setattr(
        "framework.batch.processor.schedule_outbox_apply", lambda *_args: events.append(("schedule", None))
    )
    monkeypatch.setattr(
        "framework.batch.processor.notify_conversation_stream_changed",
        lambda *_args, **_kwargs: events.append(("notify", None)),
    )
    monkeypatch.setattr("framework.batch.processor.get_database", _get_database)
    monkeypatch.setattr("framework.batch.processor.logger.error", _log_error)

    await _finalize_background_job(
        ownership=make_batch_job_ownership("sub_agent_done"),
        role="sub-agent",
        tool_call_id="sub_call_done",
        tool_name="ResearchAgent",
        conversation_id="conv_done",
        success=True,
        background_result={"ok": True},
    )

    assert [event[0] for event in events] == [
        "mark_terminal",
        "complete_execution_part",
        "enqueue_outbox",
        "rollback",
    ]
    assert logged_errors[0][0] == "Failed to finalize background sub-agent job"
    assert logged_errors[0][1]["extra"]["error"] == "outbox insert failed"


@pytest.mark.asyncio
async def test_finalize_ignores_non_contract_terminal_outcome_in_result_body(monkeypatch):
    """A tool result that happens to carry a non-contract ``terminal_outcome``
    key must not strand finalization — the stray value is dropped, not raised.
    """
    from framework.batch.processor import _finalize_background_job

    events: list[tuple[str, Any]] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def commit(self):
            events.append(("commit", None))

        async def rollback(self):
            events.append(("rollback", None))

    session = _Session()

    async def _mark_terminal(_session, **kwargs):
        events.append(("mark_terminal", kwargs))
        return True

    async def _complete_execution_part(**kwargs):
        events.append(("complete_execution_part", kwargs))
        return SimpleNamespace(id="sub_call_stray__response")

    async def _enqueue_outbox(*_args, **_kwargs):
        events.append(("enqueue_outbox", None))
        return "outbox_row_1"

    async def _get_database():
        class _DB:
            def async_session_factory(self):
                return session

            async def get_parts_by_call_id(self, _call_id):
                return []

        return _DB()

    monkeypatch.setattr(
        "framework.batch.processor.mark_async_job_terminal_in_session",
        _mark_terminal,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.complete_execution_part",
        _complete_execution_part,
    )
    monkeypatch.setattr("framework.batch.processor.enqueue_outbox_in_session", _enqueue_outbox)
    monkeypatch.setattr(
        "framework.batch.processor.schedule_outbox_apply", lambda *_args: events.append(("schedule", None))
    )
    monkeypatch.setattr(
        "framework.batch.processor.notify_conversation_stream_changed",
        lambda *_args, **_kwargs: events.append(("notify", None)),
    )
    monkeypatch.setattr("framework.batch.processor.get_database", _get_database)

    await _finalize_background_job(
        ownership=make_batch_job_ownership("sub_agent_stray"),
        role="sub-agent",
        tool_call_id="sub_call_stray",
        tool_name="ResearchAgent",
        conversation_id="conv_stray",
        success=True,
        background_result={"ok": True, "terminal_outcome": "not_a_contract_value"},
    )

    event_names = [event[0] for event in events]
    assert "commit" in event_names
    assert "rollback" not in event_names
    complete_kwargs = next(kwargs for name, kwargs in events if name == "complete_execution_part")
    assert complete_kwargs["status"] == "completed"
    assert complete_kwargs["extra_metadata"] is None


@pytest.mark.asyncio
async def test_message_parent_aggregate_budget_blocks_distinct_children(monkeypatch):
    """AGGREGATE BUDGET: once the per-conversation aggregate cap is hit, further
    interim wakes don't fire and nothing is persisted — even though each call is a
    DISTINCT child within its own per-child budget. The per-child budget alone
    cannot bound this (every child reads wake_count==1)."""
    monkeypatch.setenv("CONVERSATION_WAKE_BUDGET", "2")
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)
    wakes: list[dict] = []

    async def _get_status(_task_id):
        return _sub_agent_job()

    async def _incr(_job_id):
        # Each call is a fresh child: its OWN per-child counter is always 1.
        return 1

    # Stub the aggregate counter so the test owns the sequence (1, 2, 3, ...)
    # rather than reading a real Redis-backed counter. _reset_for_testing only
    # clears the process-local fallback dict; under CI's Redis the shared key
    # (and 960s TTL) would otherwise carry over increments from sibling
    # message_parent tests on the same conv_1, pushing the first call already
    # over the budget of 2. Driving the count here makes the budget assertion
    # deterministic and Redis-independent.
    aggregate_count = 0

    async def _incr_conversation(*, tenant_id, conversation_id):
        nonlocal aggregate_count
        aggregate_count += 1
        return aggregate_count

    async def _wake(**kwargs):
        wakes.append(kwargs)

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr(background_sub_agents, "increment_conversation_wake_count", _incr_conversation)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        first = await background_sub_agents.message_parent(
            "msg 1", mode="send_and_continue", **_message_parent_runtime_kwargs()
        )
        second = await background_sub_agents.message_parent(
            "msg 2", mode="send_and_continue", **_message_parent_runtime_kwargs()
        )
        third = await background_sub_agents.message_parent(
            "msg 3", mode="send_and_continue", **_message_parent_runtime_kwargs()
        )
    finally:
        clear_context()

    assert first["sent"] is True
    assert second["sent"] is True
    # Third is over the aggregate cap of 2: not sent, parent not woken.
    assert third["sent"] is False
    assert third["parent_wake_enqueued"] is False
    assert "aggregate" in third["note"]
    # Only the two within-budget messages persisted in the child scope.
    child_parts = await store.get_conversation_parts("conv_1", parent_call_id="sub_call_1")
    assert len(child_parts) == 2


@pytest.mark.asyncio
async def test_wake_parent_prompt_directs_reply_when_wants_reply(monkeypatch):
    """A reply request names the delivery tool without assuming stale child status."""
    seed_calls: dict = {}

    async def _trigger_agent_follow_up(**kwargs):
        seed_calls.update(kwargs)
        return AgentFollowUpResult(seed_part_id=kwargs["seed_part_id"], skipped=False)

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    from framework.batch.processor import wake_parent_with_child_message

    await wake_parent_with_child_message(
        job_id=background_sub_agents.sub_agent_async_job_id("conv_1", "sub_call_1"),
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="sub_call_1",
        message="Which dataset should I use?",
        wants_reply=True,
        seq=7,
    )
    prompt = seed_calls["prompt"]
    assert "message_sub_agent" in prompt
    assert "if the task still accepts messages" in prompt
    assert "claiming it remains blocked" in prompt
    assert background_sub_agents.sub_agent_async_job_id("conv_1", "sub_call_1") in prompt


@pytest.mark.asyncio
async def test_message_parent_send_and_wait_signals_parent_ran_no_reply(monkeypatch):
    """SIGNAL: on a send_and_wait timeout where the parent's wake turn ran but did
    not reply, the result distinguishes 'parent ran, no reply' from 'wake never
    ran', and instructs the child to proceed with a stated assumption. Before this
    the child got an undifferentiated 'no reply' note."""
    from framework.batch.processor import child_message_wake_seed_part_id
    from framework.services.conversation_service import ConversationService

    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        # Still running: the poller polls for the whole timeout window (a
        # send_and_wait child is not terminal), giving the concurrent wake time to
        # persist its seed before the no-reply branch checks for it.
        return _sub_agent_job(status="processing")

    async def _incr(_job_id):
        return 1

    async def _wake(**kwargs):
        # Model the parent turn running: persist the deterministic wake seed part
        # in root scope (what trigger_agent_follow_up does) but post NO reply.
        seed_id = child_message_wake_seed_part_id(kwargs["job_id"], kwargs["seq"])
        seq = await ConversationService.reserve_conversation_part_seq_block("conv_1", 2)
        await ConversationService.add_user_message_part(
            conversation_id="conv_1",
            content="wake",
            seq=seq,
            part_id=seed_id,
            extra_metadata={"ui_hidden": True},
        )

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "Should I include archived rows?",
            mode="send_and_wait",
            timeout_seconds=0.05,
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["reply_ready"] is False
    assert result["parent_ran"] is True
    assert result["no_reply_reason"] == "parent_ran_no_reply"
    assert "assumption" in result["note"]


@pytest.mark.asyncio
async def test_message_parent_send_and_wait_signals_wake_not_observed(monkeypatch):
    """SIGNAL (other branch): when no wake seed exists at timeout, the child is told
    the wake was not observed (distinct reason), still with a stated-assumption
    instruction."""
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant_1", user_id=canonical_test_user_id("user_1"), agent_id=_CHILD_AGENT_ID
    )
    store = _InMemoryPartStore()
    _bind_in_memory_db(monkeypatch, store)

    async def _get_status(_task_id):
        return _sub_agent_job(status="completed")

    async def _incr(_job_id):
        return 1

    async def _wake(**_kwargs):
        # Wake never persists a seed (models a wake that has not run yet).
        return None

    monkeypatch.setattr(background_sub_agents, "get_status", _get_status)
    monkeypatch.setattr(background_sub_agents, "increment_child_message_wake_count", _incr)
    monkeypatch.setattr("framework.batch.processor.wake_parent_with_child_message", _wake)

    try:
        result = await background_sub_agents.message_parent(
            "Should I include archived rows?",
            mode="send_and_wait",
            timeout_seconds=0.05,
            **_message_parent_runtime_kwargs(),
        )
    finally:
        clear_context()

    assert result["reply_ready"] is False
    assert result["parent_ran"] is False
    assert result["no_reply_reason"] == "wake_not_observed"
    assert "assumption" in result["note"]
