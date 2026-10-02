"""
Structured user elicitation tool.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import Field, ValidationError
from typing_extensions import NotRequired, TypedDict

from framework import ToolRuntimeContext, tool
from framework.cancellation import OperationCancelled
from framework.context.tool_context import is_interactive_client
from framework.exceptions import ToolError, ToolExecutionError
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventMetadata, EventType
from framework.models.question_models import QuestionItem, QuestionRequest, QuestionResponse
from framework.security.redaction import redact_text
from framework.services.execution_contract import TERMINAL_OUTCOME_QUESTION_ANSWERED, TERMINAL_OUTCOME_QUESTION_TIMEOUT
from framework.services.question_manager import get_question_manager

logger = get_logger()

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
            question = QuestionItem.model_validate(raw)
        except ValidationError as e:
            problems = "; ".join(
                f"{'.'.join(str(loc) for loc in error['loc']) or 'question'}: {error['msg']}"
                for error in e.errors(include_url=False, include_input=False)
            )
            raise ToolError(
                tool_name="ask_question",
                message=redact_text(f"Invalid question at index {i}: {problems}"),
                error_type="VALIDATION_ERROR",
                is_retryable=False,
                inputs={"question_index": i},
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
    label="Ask Question",
    tags=["elicitation", "clarification", "questions"],
    group="Agent Capabilities",
    icon="document_text",
    description=(
        "Ask the user up to 3 structured questions and wait up to 300 seconds. "
        "Each questions[] item must be an object {id, prompt, options?, allow_multiple?, allow_freeform?} "
        "— never bare strings. "
        "Use only when an action is hard to reverse and materially ambiguous, required access is missing, "
        "or the request is genuinely underdetermined; otherwise state the assumption and proceed. "
        "Interactive clients return {request_id, answers, responder, status, timed_out, skipped, terminal_outcome}, "
        "with status answered, timeout, or skipped. "
        "Non-interactive clients return {request_id, questions, status, timed_out, message}, "
        "with status needs_user_response."
    ),
    show_prompt_to_user=True,
)
async def ask_question(
    questions: Annotated[list[QuestionPayload], Field(min_length=1, max_length=_MAX_QUESTIONS)],
    *,
    runtime: ToolRuntimeContext,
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

    """
    parsed_questions = _validate_questions(questions)

    call_id = runtime.execution.call_id

    request = QuestionRequest(
        tool_name="ask_question",
        questions=parsed_questions,
        conversation_id=runtime.conversation.conversation_id,
        user_id=runtime.identity.user_id,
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
        parent_call_id=runtime.execution.parent_call_id,
        root_call_id=runtime.execution.root_call_id,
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
        response = await _wait_for_response_or_cancellation(
            response_future=response_future,
            cancellation_token=runtime.cancellation_token,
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

    if response.timed_out:
        resolution_type = EventType.QUESTION_TIMEOUT
        resolution_status = "timeout"
        resolution_description = "Question timed out"
        terminal_outcome = TERMINAL_OUTCOME_QUESTION_TIMEOUT
    elif response.skipped:
        # Keep QUESTION_ANSWERED + empty answers so existing clients treat this as skipped.
        resolution_type = EventType.QUESTION_ANSWERED
        resolution_status = "skipped"
        resolution_description = "Question skipped"
        terminal_outcome = TERMINAL_OUTCOME_QUESTION_ANSWERED
    elif not response.answers:
        raise ToolExecutionError(
            message="Question response has no answers and was not marked skipped",
            tool_name="ask_question",
            inputs={"request_id": request.id},
            execution_id=call_id,
            is_retryable=False,
            error_type="QUESTION_RESPONSE_INVALID",
        )
    else:
        resolution_type = EventType.QUESTION_ANSWERED
        resolution_status = "answered"
        resolution_description = "Question answered"
        terminal_outcome = TERMINAL_OUTCOME_QUESTION_ANSWERED

    yield Event(
        type=resolution_type,
        call_id=call_id,
        parent_call_id=runtime.execution.parent_call_id,
        root_call_id=runtime.execution.root_call_id,
        content={
            "id": request.id,
            "tool_name": request.tool_name,
            "answers": response.answers,
            "responder": response.responder,
            "status": resolution_status,
            "timed_out": response.timed_out,
            "skipped": resolution_status == "skipped",
        },
        metadata=_BASE_METADATA.with_description(resolution_description).with_terminal_outcome(
            terminal_outcome,
            execution_status="completed",
        ),
    )

    yield {
        "request_id": request.id,
        "answers": response.answers,
        "responder": response.responder,
        "status": resolution_status,
        "timed_out": response.timed_out,
        "skipped": resolution_status == "skipped",
        "terminal_outcome": terminal_outcome,
    }
