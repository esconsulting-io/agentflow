"""
Structured user elicitation tool.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
import uuid

from typing_extensions import NotRequired, TypedDict

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.exceptions import ToolError, ToolExecutionError
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventMetadata, EventType
from framework.models.question_models import QuestionItem, QuestionRequest, QuestionResponse
from framework.services.question_manager import get_question_manager

logger = get_logger()

_QUESTION_AGENT_NAMES = (
    MAIN_AGENT_NAME,
    "MeetingsAgent",
    "EmailsAgent",
    "RecordsAgent",
    "TasksAgent",
    "ResearchAgent",
    "SnowflakeAgent",
)

_BASE_METADATA = EventMetadata(
    icon="document_text",
    display_name="ask_question",
    label="Ask Question",
    content_type="question",
    show_prompt_to_user=True,
)


class QuestionOptionPayload(TypedDict):
    id: str
    label: str


class QuestionPayload(TypedDict):
    id: str
    prompt: str
    options: list[QuestionOptionPayload]
    allow_multiple: NotRequired[bool]
    allow_freeform: NotRequired[bool]


def _validate_questions(raw_questions: list[QuestionPayload]) -> list[QuestionItem]:
    if not isinstance(raw_questions, list) or not raw_questions:
        raise ToolError(
            tool_name="ask_question",
            message="questions must be a non-empty list",
            error_type="VALIDATION_ERROR",
            inputs={"questions": raw_questions},
        )
    parsed: list[QuestionItem] = []
    for i, raw in enumerate(raw_questions):
        try:
            parsed.append(QuestionItem.model_validate(raw))
        except Exception as e:
            raise ToolError(
                tool_name="ask_question",
                message=f"Invalid question at index {i}: {e}",
                error_type="VALIDATION_ERROR",
                inputs={"question": raw},
            ) from e
    return parsed


@tool(
    agent=list(_QUESTION_AGENT_NAMES),
    label="Ask Question",
    tags=["elicitation", "clarification", "questions"],
    group="Agent Capabilities",
    icon="document_text",
    description=("Ask the user one or more structured multiple-choice questions and wait for a response."),
    show_prompt_to_user=True,
)
async def ask_question(
    questions: list[QuestionPayload],
    **kwargs,
) -> AsyncGenerator[Any, None]:
    """
    Ask structured questions and pause until user feedback is submitted.

    Args:
        questions: List of question payloads.
            Each item should include:
            - id: unique string id
            - prompt: the question text
            - options: list of {id, label}
            - allow_multiple: optional bool
            - allow_freeform: optional bool
            Never call this tool without the `questions` array.

    Remaining kwargs are framework-injected (call_id, conversation_id, etc.).
    """
    parsed_questions = _validate_questions(questions)

    manager = get_question_manager()

    call_id = kwargs.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        call_id = f"question_{uuid.uuid4().hex[:8]}"

    request = QuestionRequest(
        tool_name="ask_question",
        questions=parsed_questions,
        conversation_id=kwargs.get("conversation_id"),
        user_id=kwargs.get("user_id"),
        call_id=call_id,
    )

    response_future = manager.register_request(request)

    yield Event(
        type=EventType.QUESTION_REQUIRED,
        call_id=call_id,
        parent_call_id=kwargs.get("parent_call_id"),
        root_call_id=kwargs.get("root_call_id"),
        content={
            "id": request.id,
            "tool_name": request.tool_name,
            "questions": [q.model_dump() for q in parsed_questions],
            "conversation_id": request.conversation_id,
            "call_id": call_id,
        },
        metadata=_BASE_METADATA.with_description("Waiting for user response..."),
    )

    try:
        response = await response_future
    except asyncio.CancelledError:
        await manager.cancel_request(request.id)
        raise

    if not isinstance(response, QuestionResponse):
        raise ToolExecutionError(
            message="Invalid question response payload",
            tool_name="ask_question",
            inputs={"request_id": request.id},
            execution_id=call_id,
            is_retryable=False,
            error_type="QUESTION_RESPONSE_INVALID",
        )

    yield Event(
        type=EventType.QUESTION_ANSWERED,
        call_id=call_id,
        parent_call_id=kwargs.get("parent_call_id"),
        root_call_id=kwargs.get("root_call_id"),
        content={
            "id": request.id,
            "tool_name": request.tool_name,
            "answers": response.answers,
            "responder": response.responder,
        },
        metadata=_BASE_METADATA.with_description("Question answered"),
    )

    yield {
        "request_id": request.id,
        "answers": response.answers,
        "responder": response.responder,
        "status": "answered",
    }
