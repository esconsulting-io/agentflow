"""``ask_question`` through ``Tool.run``, answered through the real ``POST /api/v1/questions/{id}/respond``.

The question manager is the production singleton; answers arrive over HTTP
through the FastAPI app with an authenticated principal, so ownership is
enforced by the endpoint exactly as in production.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import time
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.models.executable import EventType
from framework.registry import tool_registry
from framework.services import question_manager as question_manager_module
from framework.services.question_manager import get_question_manager
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.tools.background_children import BackgroundChildren, background_children

pytestmark = [pytest.mark.integration]

_QUESTIONS = [
    {
        "id": "region",
        "prompt": "Which region should the rollout start in?",
        "options": [{"id": "emea", "label": "EMEA"}, {"id": "amer", "label": "Americas"}],
    }
]


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


def _runtime(harness: BackgroundChildren, *, interactive: bool = True) -> Any:
    return build_tool_runtime_context(
        call_id=f"call_ask_{time.monotonic_ns()}",
        conversation_id=harness.conversation_id,
        agent_id=harness.agent_ids["MainAgent"],
        tenant_id=harness.tenant,
        user_id=harness.user_id,
        request_context=RuntimeContext(
            memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT, interactive_client=interactive
        ),
    )


class Asked:
    """A running ``ask_question`` call: its events, and the request id once the question is shown."""

    def __init__(self, harness: BackgroundChildren, questions: list[dict[str, Any]], *, interactive: bool = True):
        self.events: list[Any] = []
        self.shown = asyncio.Event()
        tool = tool_registry.get_tool("ask_question")
        assert tool is not None
        runtime = _runtime(harness, interactive=interactive)

        async def run() -> None:
            async for event in tool.run({"questions": questions}, runtime=runtime):
                self.events.append(event)
                if event.type == EventType.QUESTION_REQUIRED:
                    self.shown.set()

        self.task = asyncio.create_task(run())

    async def request_id(self) -> str:
        await asyncio.wait_for(self.shown.wait(), 30)
        (required,) = [event for event in self.events if event.type == EventType.QUESTION_REQUIRED]
        return required.content["id"]

    async def result(self) -> Any:
        await asyncio.wait_for(self.task, 30)
        errors = [event.content for event in self.events if event.type == EventType.ERROR]
        assert errors == []
        (end,) = [event for event in self.events if event.type == EventType.END]
        return end.content["result"]

    async def error(self) -> dict[str, Any]:
        await asyncio.wait_for(self.task, 30)
        (error,) = [event.content for event in self.events if event.type == EventType.ERROR]
        return error


def _client(harness: BackgroundChildren, user_id: str) -> AsyncClient:
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=user_id, tenant_name=harness.tenant, principal_type="user", token_scopes=[]
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _clear_overrides() -> Any:
    yield
    app.dependency_overrides.pop(get_current_user, None)


async def test_only_the_owner_answers_and_the_result_is_status_and_answers(children) -> None:
    """Fails when another user can answer, or when the answered result carries identity padding."""
    harness: BackgroundChildren = await children(lambda _call: ["unused"])
    asked = Asked(harness, _QUESTIONS)
    request_id = await asked.request_id()

    async with _client(harness, canonical_test_user_id("intruder")) as intruder:
        refused = await intruder.post(f"/api/v1/questions/{request_id}/respond", json={"answers": {"region": "emea"}})
    assert refused.status_code == 403
    assert not asked.task.done()

    async with _client(harness, harness.user_id) as owner:
        answered = await owner.post(f"/api/v1/questions/{request_id}/respond", json={"answers": {"region": "emea"}})
    assert answered.status_code == 200
    assert await asked.result() == {
        "status": "answered",
        "answers": {"region": "emea"},
        "terminal_outcome": "question_answered",
    }
    (resolution,) = [event for event in asked.events if event.type == EventType.QUESTION_ANSWERED]
    assert resolution.content["responder"] == harness.user_id
    assert resolution.content["answers"] == {"region": "emea"}


async def test_unanswered_questions_say_what_to_do_next(children, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a timeout, a skip or a client that cannot answer leaves the model without a next step."""
    harness: BackgroundChildren = await children(lambda _call: ["unused"])
    monkeypatch.setattr(question_manager_module, "DEFAULT_QUESTION_TIMEOUT_SECONDS", 1)

    timed_out = Asked(harness, _QUESTIONS)
    assert await timed_out.result() == {
        "status": "timeout",
        "answers": {},
        "terminal_outcome": "question_timeout",
        "message": "No answer within the timeout. Proceed on a stated assumption, or stop and say what you need.",
    }

    monkeypatch.setattr(question_manager_module, "DEFAULT_QUESTION_TIMEOUT_SECONDS", 30)
    skipped = Asked(harness, _QUESTIONS)
    skipped_id = await skipped.request_id()
    # What a fresh user prompt does to a pending question (auto_skip_pending_question_requests).
    assert await get_question_manager().respond_to_question(
        request_id=skipped_id, responder=harness.user_id, answers={}, skipped=True
    )
    assert await skipped.result() == {
        "status": "skipped",
        "answers": {},
        "terminal_outcome": "question_answered",
        "message": "The user skipped these questions. Proceed on a stated assumption.",
    }

    started = time.monotonic()
    headless = Asked(harness, _QUESTIONS, interactive=False)
    result = await headless.result()
    assert time.monotonic() - started < 1.0
    assert result == {
        "status": "needs_user_response",
        "questions": [
            {
                "id": "region",
                "prompt": "Which region should the rollout start in?",
                "options": [{"id": "emea", "label": "EMEA"}, {"id": "amer", "label": "Americas"}],
                "allow_multiple": False,
                "allow_freeform": False,
            }
        ],
        "message": "No live client can answer. End your turn and ask these questions in your reply; the user's next "
        "message is the answer.",
    }


async def test_malformed_questions_are_rejected_without_echoing_input(children) -> None:
    """Fails when duplicate ids collapse answers, when an unbounded id is accepted, or when a rejection echoes the
    input or a pydantic URL back to the model."""
    harness: BackgroundChildren = await children(lambda _call: ["unused"])
    duplicate = await Asked(harness, [_QUESTIONS[0], {**_QUESTIONS[0], "prompt": "Again?"}]).error()
    assert duplicate["error_type"] == "VALIDATION_ERROR"
    assert duplicate["retryable"] is False
    assert duplicate["error_message"] == "Question ids must be unique; repeated: region."

    single_choice = await Asked(
        harness, [{"id": "pick", "prompt": "SECRET-PROMPT?", "options": [{"id": "only", "label": "Only"}]}]
    ).error()
    assert single_choice["error_type"] == "VALIDATION_ERROR"
    assert single_choice["error_message"] == (
        "Invalid question at index 0: Value error, choice questions require at least 2 options unless "
        "allow_freeform is true"
    )
    assert "SECRET-PROMPT" not in str(single_choice)
    assert "errors.pydantic.dev" not in str(single_choice)

    spaced_id = await Asked(harness, [{**_QUESTIONS[0], "id": "two words"}]).error()
    assert spaced_id["error_type"] == "ToolValidationError"
    four = await Asked(harness, [{**_QUESTIONS[0], "id": f"q{index}"} for index in range(4)]).error()
    assert four["error_type"] == "ToolValidationError"
