"""Production-regression coverage for ask_question.

These tests encode failure modes observed in LLM Obs / Usage, not schema
inventories or prompt-prose substrings. A reintroduced production bug must
fail at least one assertion here.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from jsonschema import ValidationError as JsonSchemaValidationError, validate
import pytest

from framework.context.tool_context import current_interactive_client
from framework.models.executable import EventType
from framework.models.question_models import QuestionItem, QuestionOption, QuestionRequest, QuestionResponse
from framework.services.agent_chat_runtime import auto_skip_pending_question_requests
from framework.services.question_manager import QuestionManager
from framework.tools.runtime_context import RuntimeContext, build_tool_runtime_context
from tools.internal import ask_question as ask_question_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _choice_questions() -> list[dict]:
    return [
        {
            "id": "q1",
            "prompt": "Pick one",
            "options": [
                {"id": "a", "label": "Option A"},
                {"id": "b", "label": "Option B"},
            ],
        }
    ]


def _freeform_question(**overrides) -> dict:
    payload = {"id": "details", "prompt": "What details should I use?", "allow_freeform": True}
    payload.update(overrides)
    return payload


def _result_payload(events) -> dict:
    return next(
        event.content
        for event in events
        if event.type == EventType.DELTA and isinstance(event.content, dict) and "status" in event.content
    )


async def _run_ask_question(
    monkeypatch: pytest.MonkeyPatch,
    *,
    response: QuestionResponse,
    interactive: bool = True,
    questions: list[dict] | None = None,
):
    class StubQuestionManager:
        def register_request(self, request):
            future = asyncio.get_running_loop().create_future()
            future.set_result(
                QuestionResponse(
                    request_id=request.id,
                    responder=response.responder,
                    answers=response.answers,
                    timed_out=response.timed_out,
                    skipped=response.skipped,
                )
            )
            return future

        async def cancel_request(self, _request_id: str) -> bool:
            return True

    monkeypatch.setattr(ask_question_module, "get_question_manager", lambda: StubQuestionManager())
    tool = ask_question_module.ask_question.get()
    return [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(
                call_id="call_question",
                request_context=RuntimeContext(memory_enabled=True, interactive_client=interactive),
            ),
            input=json.dumps({"questions": questions or _choice_questions()}),
            stream=True,
            verbose=False,
        )
    ]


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
        "framework.services.agent_chat_runtime.ConversationService.list_markers",
        list_markers,
    )
    monkeypatch.setattr(
        "framework.services.agent_chat_runtime.ConversationService.resolve_marker",
        resolve_marker,
    )
    monkeypatch.setattr(
        "framework.services.agent_chat_runtime.get_question_manager",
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


async def test_ask_question_closing_after_question_event_cancels_request(monkeypatch: pytest.MonkeyPatch):
    cancelled_requests: list[str] = []

    class FakeManager:
        def __init__(self) -> None:
            self.request_id = ""

        def register_request(self, request):
            self.request_id = request.id
            return asyncio.get_running_loop().create_future()

        async def cancel_request(self, request_id: str):
            cancelled_requests.append(request_id)
            return True

    manager = FakeManager()
    monkeypatch.setattr(ask_question_module, "get_question_manager", lambda: manager)

    generator = ask_question_module.ask_question(
        [_freeform_question()],
        runtime=build_tool_runtime_context(
            call_id="call_question",
            request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
        ),
    )
    interactive_token = current_interactive_client.set(True)
    try:
        first = await generator.__anext__()
        assert first.type == EventType.QUESTION_REQUIRED
        await generator.aclose()
    finally:
        current_interactive_client.reset(interactive_token)
    assert cancelled_requests == [manager.request_id]
