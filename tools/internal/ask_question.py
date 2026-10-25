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
from framework.exceptions import ToolError, ToolExecutionError
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventMetadata, EventType
from framework.models.question_models import QuestionItem, QuestionRequest, QuestionResponse
from framework.security.redaction import redact_text
from framework.services.execution_contract import TERMINAL_OUTCOME_QUESTION_ANSWERED, TERMINAL_OUTCOME_QUESTION_TIMEOUT
from framework.services.nonblocking_questions import create_nonblocking_question
from framework.services.question_manager import get_question_manager

logger = get_logger()

_MAX_QUESTIONS = 3
_MAX_QUESTION_ID_CHARS = 64
_QUESTION_ID_PATTERN = r"^[A-Za-z0-9_-]+$"
_HEADLESS_MESSAGE = (
    "No live client can answer. End your turn and ask these questions in your reply; the user's next message is "
    "the answer."
)
_TIMEOUT_MESSAGE = "No answer within the timeout. Proceed on a stated assumption, or stop and say what you need."
_SKIPPED_MESSAGE = "The user skipped these questions. Proceed on a stated assumption."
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


def _require_nonblocking_caller(runtime: ToolRuntimeContext) -> tuple[str, str, str]:
    """Return (conversation_id, user_id, root_call_id) or explain why waiting is required."""
    execution = runtime.execution
    if execution.root_call_id is None or execution.parent_call_id != execution.root_call_id:
        raise ToolError(
            tool_name="ask_question",
            message=(
                "wait_for_answer=false is only available to the root agent talking directly to the user. "
                "A delegated agent cannot address the user; return the question to your caller instead."
            ),
            error_type="VALIDATION_ERROR",
            inputs={"wait_for_answer": False},
        )
    if not runtime.client.interactive:
        raise ToolError(
            tool_name="ask_question",
            message=(
                "wait_for_answer=false requires an interactive client that can answer later. "
                "Call ask_question without wait_for_answer, or state your assumption and continue."
            ),
            error_type="VALIDATION_ERROR",
            inputs={"wait_for_answer": False},
        )
    conversation_id = runtime.conversation.conversation_id
    user_id = runtime.identity.user_id
    if conversation_id is None or user_id is None:
        raise ToolError(
            tool_name="ask_question",
            message="wait_for_answer=false requires a persisted conversation and an authenticated user.",
            error_type="VALIDATION_ERROR",
            inputs={"wait_for_answer": False},
        )
    return conversation_id, user_id, execution.root_call_id


async def _ask_without_waiting(
    parsed_questions: list[QuestionItem],
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    conversation_id, user_id, root_call_id = _require_nonblocking_caller(runtime)
    call_id = runtime.execution.call_id
    request = QuestionRequest(
        tool_name="ask_question",
        questions=parsed_questions,
        conversation_id=conversation_id,
        user_id=user_id,
        call_id=call_id,
    )
    # Durable before visible: the user can answer as soon as the event renders.
    await create_nonblocking_question(request, root_call_id=root_call_id)
    yield Event(
        type=EventType.QUESTION_REQUIRED,
        call_id=call_id,
        parent_call_id=runtime.execution.parent_call_id,
        root_call_id=root_call_id,
        content={
            "id": request.id,
            "tool_name": request.tool_name,
            "questions": [q.model_dump() for q in parsed_questions],
            "conversation_id": conversation_id,
            "call_id": call_id,
            "wait_for_answer": False,
        },
        metadata=_BASE_METADATA.with_description("Question asked — continuing"),
    )
    yield {
        "status": "pending",
        "message": "State your assumption, continue, and adjust when the answer arrives.",
    }


class QuestionOptionPayload(TypedDict):
    id: Annotated[str, Field(min_length=1, max_length=_MAX_OPTION_ID_CHARS)]
    label: Annotated[str, Field(min_length=1, max_length=_MAX_OPTION_LABEL_CHARS)]


class QuestionPayload(TypedDict):
    id: Annotated[str, Field(min_length=1, max_length=_MAX_QUESTION_ID_CHARS, pattern=_QUESTION_ID_PATTERN)]
    prompt: Annotated[str, Field(min_length=1, max_length=_MAX_PROMPT_CHARS)]
    options: NotRequired[Annotated[list[QuestionOptionPayload], Field(max_length=_MAX_OPTIONS_PER_QUESTION)]]
    allow_multiple: NotRequired[bool]
    allow_freeform: NotRequired[bool]


def _validation_error(message: str, inputs: dict[str, Any]) -> ToolError:
    logger.info(
        "ask_question rejected",
        event="ask_question.rejected",
        data={"error_type": "VALIDATION_ERROR", **inputs},
    )
    return ToolError(
        tool_name="ask_question",
        message=redact_text(message),
        error_type="VALIDATION_ERROR",
        is_retryable=False,
        inputs=inputs,
    )


def _validate_questions(raw_questions: list[QuestionPayload]) -> list[QuestionItem]:
    """Apply the question shape rules the schema cannot express (choices, unique ids)."""
    parsed: list[QuestionItem] = []
    for index, raw in enumerate(raw_questions):
        try:
            parsed.append(QuestionItem.model_validate(raw))
        except ValidationError as e:
            problems = "; ".join(
                f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" if error["loc"] else error["msg"]
                for error in e.errors(include_url=False, include_input=False)
            )
            raise _validation_error(f"Invalid question at index {index}: {problems}", {"question_index": index}) from e
    ids = [question.id for question in parsed]
    duplicates = sorted({question_id for question_id in ids if ids.count(question_id) > 1})
    if duplicates:
        raise _validation_error(
            f"Question ids must be unique; repeated: {', '.join(duplicates)}.", {"duplicate_ids": duplicates}
        )
    return parsed


@tool(
    label="Ask Question",
    tags=["elicitation", "clarification", "questions"],
    group="Agent Capabilities",
    icon="document_text",
    description=(
        "Ask the user up to 3 structured questions in the chat and wait for the answers with no timeout by default; "
        "this blocks your turn. Use only when an action is hard to reverse and materially ambiguous, required "
        "access is missing, or the request is genuinely underdetermined; otherwise state your assumption and "
        "proceed. Each questions[] item is an object {id, prompt, options?, allow_multiple?, "
        "allow_freeform?}, never a bare string; ids are unique. Returns {status, answers, terminal_outcome}: "
        "status answered (answers maps each question id to the chosen option id(s) or the typed text), "
        "skipped or timeout (answers empty, with a message: proceed on a stated assumption). With no live "
        "client it returns at once {status: needs_user_response, questions, message}: end your turn and "
        "restate the questions in your reply. Set wait_for_answer=false for an optional question whose answer "
        "would improve the result but does not block it: it returns at once {status: pending, message}; state "
        "your assumption, keep working, and the answer arrives later as a question_answered system event. "
        "In an active goal, ask through checkpoint_goal(ask_user) when "
        "you have it; to have the user review a draft, use create_artifact_for_review; tool approvals are "
        "requested automatically, so never ask for them here."
    ),
    show_prompt_to_user=True,
)
async def ask_question(
    questions: Annotated[list[QuestionPayload], Field(min_length=1, max_length=_MAX_QUESTIONS)],
    wait_for_answer: bool = True,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """
    Ask structured questions and pause until user feedback is submitted.

    Args:
        questions: 1-3 question objects. Each has id (unique; letters, digits, _ or -, e.g. "region"), prompt (the
            question, up to 500 chars), and optionally options (2-8 real {id, label} choices), allow_multiple
            (pick several options) and allow_freeform (accept typed text; use it with no options for a text
            question). A choice-only question needs at least two options.
        wait_for_answer: False to ask an optional question and continue immediately
            on a stated assumption; the answer arrives later as a system event.
    """
    parsed_questions = _validate_questions(questions)

    call_id = runtime.execution.call_id
    if not wait_for_answer:
        async for item in _ask_without_waiting(parsed_questions, runtime=runtime):
            yield item
        return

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

    if not runtime.client.interactive:
        # Headless callers continue by sending the answer as the next user turn.
        yield question_required_event
        _log_resolution("needs_user_response", parsed_questions, interactive=False)
        yield {
            "status": "needs_user_response",
            "questions": required_content["questions"],
            "message": _HEADLESS_MESSAGE,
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

    _log_resolution(resolution_status, parsed_questions, interactive=True)
    result: dict[str, Any] = {
        "status": resolution_status,
        "answers": response.answers,
        # The SPA reads the tool result's terminal_outcome to settle the question card.
        "terminal_outcome": terminal_outcome,
    }
    if resolution_status == "timeout":
        result["message"] = _TIMEOUT_MESSAGE
    elif resolution_status == "skipped":
        result["message"] = _SKIPPED_MESSAGE
    yield result


def _log_resolution(status: str, questions: list[QuestionItem], *, interactive: bool) -> None:
    logger.info(
        f"ask_question resolved: {status}",
        event="ask_question.resolved",
        data={"status": status, "question_count": len(questions), "interactive": interactive},
    )
