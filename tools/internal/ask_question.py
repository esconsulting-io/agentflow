"""
Structured user elicitation tool.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated, Any
import uuid

from pydantic import Field, ValidationError
from typing_extensions import NotRequired, TypedDict

from framework import tool
from framework.cancellation import OperationCancelled
from framework.context.tool_context import is_interactive_client
from framework.exceptions import ToolError, ToolExecutionError
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventMetadata, EventType
from framework.models.question_models import QuestionItem, QuestionRequest, QuestionResponse
from framework.services.question_manager import get_question_manager

logger = get_logger()

_QUESTION_AGENT_NAMES = (
    "MainAgent",
    "MeetingsAgent",
    "EmailsAgent",
    "RecordsAgent",
    "TasksAgent",
    "ResearchAgent",
    "SnowflakeAgent",
)
_MAX_QUESTIONS = 3
_MAX_PROMPT_CHARS = 500
_MAX_OPTIONS_PER_QUESTION = 8
_MAX_OPTION_ID_CHARS = 80
_MAX_OPTION_LABEL_CHARS = 160

_BASE_METADATA = EventMetadata(
    icon="document_text",
    display_name="Ask Question",
    content_type="question",
    show_prompt_to_user=True,
)


async def _wait_for_response_or_cancellation(
    *,
    response_future: asyncio.Future,
    cancellation_token: asyncio.Event | None,
    manager: Any,
    request_id: str,
    call_id: str,
) -> QuestionResponse:
    if cancellation_token is None:
        return await response_future
    if cancellation_token.is_set():
        await manager.cancel_request(request_id)
        raise OperationCancelled(call_id)

    cancellation_wait = asyncio.create_task(cancellation_token.wait())
    try:
        done, _ = await asyncio.wait(
            {response_future, cancellation_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancellation_wait in done:
            await manager.cancel_request(request_id)
            raise OperationCancelled(call_id)
        return await response_future
    finally:
        if not cancellation_wait.done():
            cancellation_wait.cancel()


class QuestionOptionPayload(TypedDict):
    id: Annotated[str, Field(min_length=1, max_length=_MAX_OPTION_ID_CHARS)]
    label: Annotated[str, Field(min_length=1, max_length=_MAX_OPTION_LABEL_CHARS)]


class QuestionPayload(TypedDict):
    id: str
    prompt: Annotated[str, Field(min_length=1, max_length=_MAX_PROMPT_CHARS)]
    options: NotRequired[Annotated[list[QuestionOptionPayload], Field(max_length=_MAX_OPTIONS_PER_QUESTION)]]
    allow_multiple: NotRequired[bool]
    allow_freeform: NotRequired[bool]


_FREEFORM_PLACEHOLDER_OPTION_IDS = frozenset({"freeform", "free-form", "free_form", "custom", "other", "write-in"})


def _normalize_question_payload(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return raw

    normalized = dict(raw)
    options = normalized.get("options")
    if normalized.get("allow_freeform") is True and isinstance(options, list) and len(options) == 1:
        option = options[0]
        if isinstance(option, dict):
            option_id = option.get("id")
            if isinstance(option_id, str) and option_id.strip().lower() in _FREEFORM_PLACEHOLDER_OPTION_IDS:
                normalized["options"] = []
    return normalized


def _validate_questions(raw_questions: list[QuestionPayload]) -> list[QuestionItem]:
    if not isinstance(raw_questions, list):
        raise ToolError(
            tool_name="ask_question",
            message="questions must be a non-empty list",
            error_type="VALIDATION_ERROR",
            inputs={"questions": raw_questions},
        )
    if len(raw_questions) > _MAX_QUESTIONS:
        raise ToolError(
            tool_name="ask_question",
            message=f"questions cannot contain more than {_MAX_QUESTIONS} items",
            error_type="VALIDATION_ERROR",
            inputs={"question_count": len(raw_questions)},
        )
    parsed: list[QuestionItem] = []
    for i, raw in enumerate(raw_questions):
        try:
            question = QuestionItem.model_validate(_normalize_question_payload(raw))
        except ValidationError as e:
            raise ToolError(
                tool_name="ask_question",
                message=f"Invalid question at index {i}: {e}",
                error_type="VALIDATION_ERROR",
                inputs={"question": raw},
            ) from e
        if len(question.prompt) > _MAX_PROMPT_CHARS:
            raise ToolError(
                tool_name="ask_question",
                message=f"Question prompt at index {i} cannot exceed {_MAX_PROMPT_CHARS} characters",
                error_type="VALIDATION_ERROR",
                inputs={"question_id": question.id},
            )
        if len(question.options) > _MAX_OPTIONS_PER_QUESTION:
            raise ToolError(
                tool_name="ask_question",
                message=f"Question at index {i} cannot contain more than {_MAX_OPTIONS_PER_QUESTION} options",
                error_type="VALIDATION_ERROR",
                inputs={"question_id": question.id, "option_count": len(question.options)},
            )
        for option in question.options:
            if len(option.id) > _MAX_OPTION_ID_CHARS or len(option.label) > _MAX_OPTION_LABEL_CHARS:
                raise ToolError(
                    tool_name="ask_question",
                    message=(
                        f"Question option at index {i} exceeds the maximum id or label length "
                        f"({_MAX_OPTION_ID_CHARS}/{_MAX_OPTION_LABEL_CHARS})"
                    ),
                    error_type="VALIDATION_ERROR",
                    inputs={"question_id": question.id, "option_id": option.id[:_MAX_OPTION_ID_CHARS]},
                )
        parsed.append(question)
    return parsed


@tool(
    agent=list(_QUESTION_AGENT_NAMES),
    label="Ask Question",
    tags=["elicitation", "clarification", "questions"],
    group="Agent Capabilities",
    icon="document_text",
    description=(
        "Ask the user up to 3 structured choice or freeform questions and wait up to 300 seconds for a response; "
        "use only when "
        "an action is hard to reverse and materially ambiguous, required access or credentials are missing, or the "
        "request is genuinely underdetermined; otherwise, state the reasonable assumption and proceed. "
        "Returns {request_id, answers, responder, status, timed_out}; status is answered or timeout."
    ),
    show_prompt_to_user=True,
)
async def ask_question(
    questions: Annotated[list[QuestionPayload], Field(min_length=1, max_length=_MAX_QUESTIONS)],
    **kwargs,
) -> AsyncGenerator[Any, None]:
    """
    Ask structured questions and pause until user feedback is submitted.

    Args:
        questions: List of question payloads.
            Each item should include:
            - id: unique string id
            - prompt: the question text
            - options: optional list of real selectable {id, label} choices
            - allow_multiple: optional bool
            - allow_freeform: optional bool
            Use allow_freeform=true with no options for text input questions.
            Choice-only questions require at least two options.
            Never call this tool without the `questions` array.

    Remaining kwargs are framework-injected (call_id, conversation_id, etc.).
    """
    parsed_questions = _validate_questions(questions)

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
    required_content = {
        "id": request.id,
        "tool_name": request.tool_name,
        "questions": [q.model_dump() for q in parsed_questions],
        "conversation_id": request.conversation_id,
        "call_id": call_id,
    }

    question_required_event = Event(
        type=EventType.QUESTION_REQUIRED,
        call_id=call_id,
        parent_call_id=kwargs.get("parent_call_id"),
        root_call_id=kwargs.get("root_call_id"),
        content=required_content,
        metadata=_BASE_METADATA.with_description("Waiting for user response..."),
    )

    if not is_interactive_client():
        # Headless callers continue by sending the answer as the next user turn.
        yield question_required_event
        yield {
            "request_id": request.id,
            "questions": required_content["questions"],
            "status": "needs_user_response",
            "timed_out": False,
            "message": "Answer the question in the next user turn to continue.",
        }
        return

    manager = get_question_manager()

    response_future = manager.register_request(request)
    try:
        yield question_required_event
        cancellation_token = kwargs.get("cancellation_token")
        if not isinstance(cancellation_token, asyncio.Event):
            cancellation_token = None
        response = await _wait_for_response_or_cancellation(
            response_future=response_future,
            cancellation_token=cancellation_token,
            manager=manager,
            request_id=request.id,
            call_id=call_id,
        )
    except (asyncio.CancelledError, GeneratorExit):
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

    resolution_type = EventType.QUESTION_TIMEOUT if response.timed_out else EventType.QUESTION_ANSWERED
    resolution_status = "timeout" if response.timed_out else "answered"
    resolution_description = "Question timed out" if response.timed_out else "Question answered"

    yield Event(
        type=resolution_type,
        call_id=call_id,
        parent_call_id=kwargs.get("parent_call_id"),
        root_call_id=kwargs.get("root_call_id"),
        content={
            "id": request.id,
            "tool_name": request.tool_name,
            "answers": response.answers,
            "responder": response.responder,
            "status": resolution_status,
            "timed_out": response.timed_out,
        },
        metadata=_BASE_METADATA.with_description(resolution_description),
    )

    yield {
        "request_id": request.id,
        "answers": response.answers,
        "responder": response.responder,
        "status": resolution_status,
        "timed_out": response.timed_out,
    }
