"""Claim-bound Lab tool policy, projected into the normal runtime and queued child snapshots."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from framework.batch.job_store import BatchJobOwnership, current_job_claim
from framework.evals.tool_behavior import ToolBehavior, blocks_live_tool, find_tool_mock

if TYPE_CHECKING:
    from framework.execution.runtime_context import RuntimeContext


@dataclass(frozen=True)
class _BoundBehavior:
    claim: BatchJobOwnership
    behavior: ToolBehavior


_behavior: ContextVar[_BoundBehavior | None] = ContextVar("agent_lab_tool_behavior", default=None)


def stored_tool_behavior(metadata: Mapping[str, Any]) -> ToolBehavior | None:
    # Missing means legacy live execution. Never infer isolation for an already accepted historical job.
    return ToolBehavior.model_validate(metadata["tool_behavior"]) if "tool_behavior" in metadata else None


@contextmanager
def agent_lab_tool_behavior_scope(behavior: ToolBehavior | None) -> Iterator[None]:
    claim = current_job_claim()
    if claim is None:
        raise PermissionError("Lab tool behavior requires the exact processing claim")
    token = _behavior.set(_BoundBehavior(claim, behavior) if behavior is not None else None)
    try:
        yield
    finally:
        _behavior.reset(token)


def current_lab_tool_behavior() -> ToolBehavior | None:
    bound = _behavior.get()
    if bound is None:
        return None
    claim = current_job_claim()
    if claim is None or (claim.job_id, claim.token, claim.generation, claim.owner_id) != (
        bound.claim.job_id,
        bound.claim.token,
        bound.claim.generation,
        bound.claim.owner_id,
    ):
        raise PermissionError("Lab tool behavior lost its accepted processing claim")
    return bound.behavior


def apply_lab_tool_behavior(context: "RuntimeContext") -> None:
    behavior = current_lab_tool_behavior()
    if behavior is not None:
        context.tool_effects_mode = behavior.mode
        context.eval_tool_mocks = [mock.model_dump(mode="json") for mock in behavior.tool_mocks]


def lab_tool_needs_live_credentials(tool: Any) -> bool:
    behavior = current_lab_tool_behavior()
    if behavior is None:
        return True
    return find_tool_mock(
        [mock.model_dump(mode="json") for mock in behavior.tool_mocks], tool
    ) is None and not blocks_live_tool(behavior.mode, tool)
