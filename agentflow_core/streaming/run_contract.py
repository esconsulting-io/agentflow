"""Public envelopes carried in the data field of the chat and run-replay SSE streams."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel

from agentflow_core.models.executable import EventType


class _WireModel(BaseModel):
    # Extensions may attach metadata and lifecycle payloads gain additive fields.
    model_config = ConfigDict(extra="allow", strict=True)


class _Frame(_WireModel):
    run_id: str | None = None
    conversation_id: str | None = None
    parent_call_id: str | None = None
    seq: int | None = None
    event_seq: int | None = Field(default=None, ge=1, description="Position in the retained run journal.")
    sse_id: str | None = Field(default=None, description="Opaque Last-Event-ID for reconnecting.")
    timestamp: str | None = None


class _RootFrame(_Frame):
    call_id: str
    root_call_id: str


class _RecoveryFrame(_Frame):
    call_id: str | None = None
    root_call_id: str | None = None


class ExecutionFrame(_Frame):
    type: Literal[
        EventType.START,
        EventType.DELTA,
        EventType.END,
        EventType.ERROR,
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_PENDING,
        EventType.INTEGRATION_ACTION,
        EventType.QUESTION_REQUIRED,
        EventType.QUESTION_ANSWERED,
        EventType.QUESTION_TIMEOUT,
        EventType.REFINEMENT,
    ]
    call_id: str
    root_call_id: str | None = None
    content: Any
    metadata: dict[str, Any] | None = None


class _ConversationContent(_WireModel):
    conversation_id: str
    recovery_stream: str


class AcceptedContent(_ConversationContent):
    message_id: str
    conversation_run_id: str | None = None
    run_events_url: str | None = None


class RunStartedContent(_ConversationContent):
    conversation_run_id: str
    run_events_url: str | None = None


class AcceptedFrame(_RootFrame):
    type: Literal["stream_accepted"]
    content: AcceptedContent


class RunStartedFrame(_RootFrame):
    type: Literal["stream_run_started"]
    content: RunStartedContent


class DetachedContent(_WireModel):
    terminal: Literal[True]
    reason: str
    conversation_id: str | None
    recovery_stream: str | None
    message: str


class DetachedFrame(_RecoveryFrame):
    type: Literal["stream_detached"]
    content: DetachedContent


class RecoveryContent(_WireModel):
    terminal: Literal[True]
    message_id: str
    recovery_stream: str
    run_status: str | None
    already_processed: Literal[True]
    conversation_id: str
    in_progress: bool
    message: str


class RecoveryFrame(_RecoveryFrame):
    type: Literal["stream_recovery"]
    content: RecoveryContent


class CancelledContent(_WireModel):
    conversation_id: str
    run_id: str | None
    status: Literal["cancelled"]
    terminal: Literal[True]
    terminal_reason: Literal["cancelled"]


class CancelledFrame(_RootFrame):
    type: Literal["run_cancelled"]
    content: CancelledContent


def run_cancelled_event(conversation_id: str, root_call_id: str, run_id: str | None) -> dict[str, Any]:
    return CancelledFrame(
        type="run_cancelled",
        call_id=root_call_id,
        root_call_id=root_call_id,
        parent_call_id=None,
        content=CancelledContent(
            conversation_id=conversation_id,
            run_id=run_id,
            status="cancelled",
            terminal=True,
            terminal_reason="cancelled",
        ),
    ).model_dump(exclude_unset=True)


class RunStreamEvent(
    RootModel[
        Annotated[
            ExecutionFrame | AcceptedFrame | RunStartedFrame | DetachedFrame | RecoveryFrame | CancelledFrame,
            Field(discriminator="type"),
        ]
    ]
):
    """A decoded SSE data object. Producer sequence and replay cursor serve distinct purposes."""


class DirectRunReceipt(_WireModel):
    conversation_id: str
    message_id: str
    events: list[RunStreamEvent]


class AgentChatReceipt(DirectRunReceipt):
    success: bool
    run_status: str


class CallbackChatAccepted(_WireModel):
    conversation_id: str
    run_id: str
    run_status: Literal["running"]


RUN_SSE_MEDIA = {
    "schema": {"type": "string"},
    "x-sse-data-schema": {"$ref": "#/components/schemas/RunStreamEvent"},
}

AGENT_CHAT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": AgentChatReceipt, "content": {"text/event-stream": RUN_SSE_MEDIA}},
    202: {"model": CallbackChatAccepted, "description": "Accepted for callback delivery"},
}
