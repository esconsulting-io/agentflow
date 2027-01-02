"""
Structured user elicitation tool.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import Field, ValidationError
from typing_extensions import NotRequired, TypedDict

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.agents.nonblocking_questions import create_nonblocking_question
from agentflow_core.exceptions import ToolError
from agentflow_core.models.executable import Event, EventMetadata, EventType
from agentflow_core.models.question_models import QuestionItem, QuestionRequest, agent_question_item
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.principal_ref import parse_canonical_principal_id

logger = get_logger()

_MAX_QUESTIONS = 3
_MAX_QUESTION_ID_CHARS = 64
_QUESTION_ID_PATTERN = r"^[A-Za-z0-9_-]+$"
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


def _require_conversation(runtime: ToolRuntimeContext) -> tuple[str, str, str]:
    """Require the durable conversation that will receive the answer."""
    conversation_id = runtime.conversation.conversation_id
    user_id = runtime.identity.user_id
    root_call_id = runtime.execution.root_call_id
    if (
        conversation_id is None
        or user_id is None
        or root_call_id is None
        or parse_canonical_principal_id(user_id).kind != "human"
    ):
        raise ToolError(
            tool_name="ask_question",
            message="ask_question requires a persisted conversation and a human user.",
            error_type="VALIDATION_ERROR",
        )
    return conversation_id, user_id, root_call_id


class QuestionOptionPayload(TypedDict):
    id: Annotated[str, Field(min_length=1, max_length=_MAX_OPTION_ID_CHARS)]
    label: Annotated[str, Field(min_length=1, max_length=_MAX_OPTION_LABEL_CHARS)]


class QuestionPayload(TypedDict):
    id: Annotated[str, Field(min_length=1, max_length=_MAX_QUESTION_ID_CHARS, pattern=_QUESTION_ID_PATTERN)]
    prompt: Annotated[str, Field(min_length=1, max_length=_MAX_PROMPT_CHARS)]
    options: NotRequired[Annotated[list[QuestionOptionPayload], Field(max_length=_MAX_OPTIONS_PER_QUESTION)]]
    allow_multiple: NotRequired[bool]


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
            parsed.append(agent_question_item(raw))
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
    concurrency="coordination",
    conversation_local=True,
    supports_async=False,
    label="Ask Question",
    tags=["elicitation", "clarification", "questions"],
    group="Agent Capabilities",
    icon="document_text",
    description=(
        "Ask the user up to 3 structured questions in this conversation. Returns pending immediately; "
        "a response arrives as input to the same conversation, during ongoing work or in its next turn. "
        "Decide what can proceed while the answer is pending. Each questions[] item is an object "
        "{id, prompt, options?, allow_multiple?}, never a bare string; ids are unique. "
        "Ask only for missing information that materially affects the work. Users can always type an answer. "
        "Omit options when the choices are unknown. Continue independent work, "
        "including drafts, while waiting. Do not repeat a skipped question or infer approval. "
        "Tool approvals are requested automatically."
    ),
    show_prompt_to_user=True,
)
async def ask_question(
    questions: Annotated[list[QuestionPayload], Field(min_length=1, max_length=_MAX_QUESTIONS)],
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """Publish questions durably; receive their answers through ordinary conversation input."""
    parsed_questions = _validate_questions(questions)
    conversation_id, user_id, root_call_id = _require_conversation(runtime)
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
        "message": "The answer will arrive in this conversation.",
    }
