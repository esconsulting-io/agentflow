"""Nonterminal control flow for a durably parked background delegation."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal
from uuid import UUID


class DelegationParked(BaseException):
    """Unwind a worker without completing its invocation or open wait tool.

    This is not a tool failure or a retryable exception. The processor retains
    the current claim until the runner has drained, then queues the same job.
    """

    def __init__(self, task_id: str, *, continuation_kind: Literal["event_wait", "completion_review"] = "event_wait"):
        super().__init__(task_id)
        self.task_id = task_id
        self.continuation_kind = continuation_kind


class DelegationResumeUnavailable(BaseException):
    """Only explicit transient authority-provider failure before native resume."""

    def __init__(self, task_id: str):
        super().__init__(task_id)
        self.task_id = task_id


@dataclass(frozen=True)
class DelegationResumeState:
    task_id: str
    claim_token: UUID
    claim_generation: int
    turn_budget_checkpoint: Mapping[str, int | bool]
    wait_request_part_id: str | None = None
    continuation_part_id: str | None = None


_RESUMED_DELEGATION: ContextVar[DelegationResumeState | None] = ContextVar("resumed_delegation", default=None)


@contextmanager
def delegation_resume_scope(state: DelegationResumeState | None) -> Iterator[None]:
    token = _RESUMED_DELEGATION.set(state)
    try:
        yield
    finally:
        _RESUMED_DELEGATION.reset(token)


def resumed_delegation(task_id: str) -> DelegationResumeState | None:
    state = _RESUMED_DELEGATION.get()
    return state if state is not None and state.task_id == task_id else None
