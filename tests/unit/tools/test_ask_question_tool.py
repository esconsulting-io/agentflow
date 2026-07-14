import asyncio

import pytest

from framework.exceptions import ToolError
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import ask_question as ask_question_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_RUNTIME = build_tool_runtime_context(call_id="call_question")


def _freeform_question(**overrides):
    payload = {"id": "details", "prompt": "What details should I use?", "allow_freeform": True}
    payload.update(overrides)
    return payload


async def test_ask_question_closing_after_question_event_cancels_request(monkeypatch):
    cancelled_requests: list[str] = []

    class _FakeManager:
        def __init__(self) -> None:
            self.request_id = ""

        def register_request(self, request):
            self.request_id = request.id
            return asyncio.get_running_loop().create_future()

        async def cancel_request(self, request_id: str):
            cancelled_requests.append(request_id)
            return True

    manager = _FakeManager()
    monkeypatch.setattr(ask_question_module, "get_question_manager", lambda: manager)

    generator = ask_question_module.ask_question([_freeform_question()], runtime=_RUNTIME)
    first = await generator.__anext__()

    assert first.type == EventType.QUESTION_REQUIRED
    await generator.aclose()
    assert cancelled_requests == [manager.request_id]


async def test_ask_question_rejects_oversized_question_list():
    questions = [_freeform_question(id=f"q{i}") for i in range(ask_question_module._MAX_QUESTIONS + 1)]

    with pytest.raises(ToolError, match="more than 3"):
        async for _ in ask_question_module.ask_question(questions, runtime=_RUNTIME):
            pass


async def test_ask_question_rejects_oversized_prompt():
    question = _freeform_question(prompt="x" * (ask_question_module._MAX_PROMPT_CHARS + 1))

    with pytest.raises(ToolError, match="prompt"):
        async for _ in ask_question_module.ask_question([question], runtime=_RUNTIME):
            pass


async def test_ask_question_allows_freeform_with_options():
    questions = ask_question_module._validate_questions(
        [
            _freeform_question(
                id="meeting_duration",
                prompt="How long should the meeting be?",
                options=[{"id": "30m", "label": "30 minutes"}, {"id": "60m", "label": "60 minutes"}],
            )
        ]
    )

    assert questions[0].id == "meeting_duration"
    assert [option.id for option in questions[0].options] == ["30m", "60m"]


async def test_ask_question_preserves_single_freeform_option_as_real_choice():
    questions = ask_question_module._validate_questions(
        [_freeform_question(options=[{"id": "freeform", "label": "Type the account name"}])]
    )

    assert [option.id for option in questions[0].options] == ["freeform"]
