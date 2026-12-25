"""Claim-bound Lab tool policy, projected into the normal runtime and queued child snapshots."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agentflow_core.database.job_control.job_claim import BatchJobOwnership, current_job_claim
from agentflow_core.evals.tool_behavior import ToolBehavior, blocks_live_tool, find_tool_mock
from agentflow_core.exceptions import ToolError
from agentflow_core.models.recorded_tool_call import RecordedToolCall, recorded_call_key
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.execution.runtime_context import RuntimeContext


@dataclass(frozen=True)
class _BoundBehavior:
    claim: BatchJobOwnership
    behavior: ToolBehavior
    # The recorded calls this lane run has not consumed yet, per call key in recorded order.
    unconsumed: dict[str, list[RecordedToolCall]] = field(default_factory=dict)


def _unconsumed_recorded_calls(behavior: ToolBehavior) -> dict[str, list[RecordedToolCall]]:
    pending: dict[str, list[RecordedToolCall]] = {}
    for call in behavior.recorded_tool_calls:
        pending.setdefault(call.key, []).append(call)
    return pending


_behavior: ContextVar[_BoundBehavior | None] = ContextVar("agent_lab_tool_behavior", default=None)


def stored_tool_behavior(metadata: Mapping[str, Any]) -> ToolBehavior | None:
    # Missing means legacy live execution. Never infer isolation for an already accepted historical job.
    return ToolBehavior.model_validate(metadata["tool_behavior"]) if "tool_behavior" in metadata else None


@contextmanager
def agent_lab_tool_behavior_scope(behavior: ToolBehavior | None) -> Iterator[None]:
    claim = current_job_claim()
    if claim is None:
        raise PermissionError("Lab tool behavior requires the exact processing claim")
    token = _behavior.set(
        _BoundBehavior(claim, behavior, _unconsumed_recorded_calls(behavior)) if behavior is not None else None
    )
    try:
        yield
    finally:
        _behavior.reset(token)


def _current_bound_behavior() -> _BoundBehavior | None:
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
    return bound


def current_lab_tool_behavior() -> ToolBehavior | None:
    bound = _current_bound_behavior()
    return bound.behavior if bound is not None else None


def recorded_tool_replay_active() -> bool:
    """Whether this execution is a recorded Lab lane, whose every tool call must come from the recording."""
    bound = _current_bound_behavior()
    return bound is not None and bound.behavior.mode == "recorded"


def take_recorded_tool_call(tool_name: str, arguments: JsonObject) -> RecordedToolCall:
    """Consume the next recorded result for this exact call, or refuse a call the observed turn never made."""
    bound = _current_bound_behavior()
    if bound is None or bound.behavior.mode != "recorded":
        raise RuntimeError("Recorded tool results are read only inside a recorded Lab lane")
    pending = bound.unconsumed.get(recorded_call_key(tool_name, arguments))
    if not pending:
        raise ToolError(
            f"The original response has no recorded result for this {tool_name!r} call. "
            "Recorded replay answers only the calls the original turn made, with the same arguments.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="TOOL_CALL_UNRECORDED",
        )
    return pending.pop(0)


def apply_lab_tool_behavior(context: "RuntimeContext") -> None:
    behavior = current_lab_tool_behavior()
    if behavior is not None:
        # A recorded lane never runs a tool live; calls it cannot answer from the recording fail as unrecorded.
        context.tool_effects_mode = "isolated" if behavior.mode == "recorded" else behavior.mode
        context.eval_tool_mocks = [mock.model_dump(mode="json") for mock in behavior.tool_mocks]


def lab_tool_needs_live_credentials(tool: Any) -> bool:
    behavior = current_lab_tool_behavior()
    if behavior is None:
        return True
    if behavior.mode == "recorded":
        return False
    return find_tool_mock(
        [mock.model_dump(mode="json") for mock in behavior.tool_mocks], tool
    ) is None and not blocks_live_tool(behavior.mode, tool)
