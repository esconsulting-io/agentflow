"""Agent-owned response policy for conversational root turns."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from agentflow_core.models.executable import ExecutionContext

ReplyMode = Literal["when_relevant", "mentions_only", "always"]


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
