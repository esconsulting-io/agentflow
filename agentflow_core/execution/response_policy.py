"""Agent-owned response policy for conversational root turns."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from agentflow_core.agents._models import ChatTurnPayload
    from agentflow_core.models.executable import ExecutionContext

ReplyMode = Literal["when_relevant", "mentions_only", "always"]
_NO_REPLY = "<no_reply/>"
OPTIONAL_REPLY_INSTRUCTION = (
    "Answer requests meant for you and contribute when useful. "
    "If the user asks you not to reply, people are talking to each other, or you have nothing useful to add, "
    f"do not call tools and output exactly {_NO_REPLY}."
)


def reply_mode(metadata: dict | None) -> ReplyMode:
    mode = metadata.get("reply_mode", "when_relevant") if metadata is not None else "when_relevant"
    if mode not in ("when_relevant", "mentions_only", "always"):
        raise ValueError(f"Invalid agent reply mode: {mode!r}")
    return mode


@dataclass(slots=True)
class ReplyDecision:
    conversation_id: str | None
    addressed: bool = True
    declined: bool = False
    optional: bool = False


# Delivery adapters can observe the result of a detached turn. Ordinary chat needs no adapter.
_current: ContextVar[ReplyDecision | None] = ContextVar("reply_decision", default=None)


@contextmanager
def observe_reply(conversation_id: str | None, *, addressed: bool) -> Iterator[ReplyDecision]:
    decision = ReplyDecision(conversation_id, addressed)
    token = _current.set(decision)
    try:
        yield decision
    finally:
        _current.reset(token)


def prepare_reply(
    context: "ExecutionContext", metadata: dict | None, *, addressed: bool | None = None
) -> ReplyDecision | None:
    if context.parent_call_id is not None:
        return None
    decision = _current.get()
    if decision is None or decision.conversation_id not in (None, context.conversation_id):
        decision = ReplyDecision(context.conversation_id)
    if addressed is not None:
        decision.addressed = addressed
    mode = reply_mode(metadata)
    decision.optional = mode == "when_relevant"
    decision.declined = mode == "mentions_only" and not decision.addressed
    context.reply_decision = decision
    return decision


class ReplyStream:
    """Strip reserved markup before checkpoints and streaming, retaining incomplete prefixes."""

    def __init__(self, decision: ReplyDecision) -> None:
        self.decision = decision
        self.pending = ""

    def feed(self, text: str) -> str:
        text = (self.pending + text).replace(_NO_REPLY, "")
        self.pending = ""
        for size in range(min(len(text), len(_NO_REPLY) - 1), 0, -1):
            if text.endswith(_NO_REPLY[:size]):
                self.pending = text[-size:]
                return text[:-size]
        return text

    def finish(self, payload: "ChatTurnPayload", visible: str) -> str:
        self.decision.declined = (
            payload.final_response == _NO_REPLY
            and not visible
            and not payload.tool_calls
            and not payload.generation_feedback
            and not payload.artifact_publications
            and not payload.streamed_artifact_ids
            and payload.finish_reason in (None, "stop")
        )
        if not payload.final_response and self.pending:
            return visible + self.pending
        return payload.final_response.replace(_NO_REPLY, "")
