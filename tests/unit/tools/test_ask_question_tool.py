"""Production-regression coverage for ask_question.

These tests encode failure modes observed in LLM Obs / Usage, not schema
inventories or prompt-prose substrings. A reintroduced production bug must
fail at least one assertion here.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from jsonschema import ValidationError as JsonSchemaValidationError, validate
import pytest

from agentflow_core.bundled.tools.internal import ask_question as ask_question_module
from agentflow_core.chat_runs.agent_chat_runtime import auto_skip_pending_question_requests
from agentflow_core.chat_runs.question_manager import QuestionManager
from agentflow_core.models.executable import EventType
from agentflow_core.models.question_models import QuestionItem, QuestionOption, QuestionRequest
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.asyncio]


async def test_respond_rejects_empty_answers_skip_resolves_without_them():
    """Public respond path must not accept {}; only explicit skip may resolve empty."""
    manager = QuestionManager()
    request = QuestionRequest(
        tool_name="ask_question",
        user_id="auth0|owner",
        questions=[
            QuestionItem(
                id="q1",
                prompt="Pick one",
                options=[QuestionOption(id="a", label="A"), QuestionOption(id="b", label="B")],
            )
        ],
    )
    answer_future = manager.register_request(request, timeout_seconds=30)

    with pytest.raises(ValueError, match="at least one question response"):
        await manager.respond_to_question(
            request_id=request.id,
            responder="auth0|owner",
            answers={},
        )
    assert not answer_future.done()

    skipped = await manager.respond_to_question(
        request_id=request.id,
        responder="auth0|owner",
        answers={},
        skipped=True,
    )
    assert skipped is True
    assert answer_future.done()
    response = answer_future.result()
    assert response.skipped is True
    assert response.answers == {}


async def test_auto_skip_pending_question_resolves_manager_as_skipped(monkeypatch: pytest.MonkeyPatch):
    """End-to-end auto-skip: real QuestionManager, not mock-kwargs choreography."""
    manager = QuestionManager()
    request = QuestionRequest(
        tool_name="ask_question",
        user_id="auth0|owner",
        conversation_id="conv_1",
        questions=[
            QuestionItem(
                id="q1",
                prompt="Pick one",
                options=[QuestionOption(id="a", label="A"), QuestionOption(id="b", label="B")],
            )
        ],
    )
    future = manager.register_request(request, timeout_seconds=30)

    marker = SimpleNamespace(id="marker_1", source_type="question_request", source_id=request.id)

    async def list_markers(*_args, **_kwargs):
        return [marker]

    async def resolve_marker(_marker_id):
        return marker

    monkeypatch.setattr(
        "agentflow_core.chat_runs.agent_chat_runtime.ConversationService.list_markers",
        list_markers,
    )
    monkeypatch.setattr(
        "agentflow_core.chat_runs.agent_chat_runtime.ConversationService.resolve_marker",
        resolve_marker,
    )
    monkeypatch.setattr(
        "agentflow_core.chat_runs.agent_chat_runtime.get_question_manager",
        lambda: manager,
    )

    await auto_skip_pending_question_requests(conversation_id="conv_1", user_id="auth0|owner")

    assert future.done()
    response = future.result()
    assert response.skipped is True
    assert response.answers == {}
    assert response.responder == "auth0|owner"


async def test_questions_items_must_be_objects_not_strings(monkeypatch: pytest.MonkeyPatch):
    """Prod validation error: model passed bare strings in questions[]."""
    schema = ask_question_module.ask_question.get().input_schema_openai
    with pytest.raises(JsonSchemaValidationError):
        validate({"questions": ["who should I message?", "which channel?"]}, schema)

    tool = ask_question_module.ask_question.get()
    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="call_bad_shape"),
            input=json.dumps({"questions": ["who should I message?", "which channel?"]}),
            stream=True,
            verbose=False,
        )
    ]
    errors = [event for event in events if event.type == EventType.ERROR]
    assert errors, "bare-string questions[] must fail tool execution"
    content = errors[0].content
    assert isinstance(content, dict)
    message = str(content.get("error_message") or content).lower()
    assert "dictionary" in message or "object" in message or "validation" in message


async def test_model_cannot_disable_typed_answers():
    schema = ask_question_module.ask_question.get().input_schema_openai
    question = {"id": "recipient", "prompt": "Which contact?"}
    validate({"questions": [question]}, schema)
    with pytest.raises(JsonSchemaValidationError, match="allow_freeform"):
        validate({"questions": [{**question, "allow_freeform": False}]}, schema)


async def test_isolated_question_is_persisted_before_the_card_is_visible(monkeypatch):
    from agentflow_core.execution.runtime_context import RuntimeContext

    saved = []

    async def persist(request, *, root_call_id):
        saved.append((request.conversation_id, request.id, root_call_id))

    monkeypatch.setattr(ask_question_module, "create_nonblocking_question", persist)
    runtime = build_tool_runtime_context(
        call_id="clarify",
        root_call_id="turn",
        user_id=canonical_test_user_id("reviewer"),
        conversation_id="case",
        request_context=RuntimeContext(memory_enabled=False, tool_effects_mode="isolated", eval_environment="generic"),
    )
    cards = []
    async for event in ask_question_module.ask_question.get().run(
        runtime=runtime,
        input=json.dumps({"questions": [{"id": "recipient", "prompt": "Which contact?"}]}),
        stream=True,
        verbose=False,
    ):
        assert event.type != EventType.ERROR, event.content
        if event.type == EventType.QUESTION_REQUIRED:
            assert saved == [("case", event.content["id"], "turn")]
            question = event.content["questions"][0]
            assert question["allow_freeform"] is True
            cards.append(question["prompt"])
    assert cards == ["Which contact?"]
