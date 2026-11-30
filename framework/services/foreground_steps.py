"""Positive phase evidence for the existing single approved foreground step.

Transcript bodies remain in conversation parts. Absence of this record never
proves an old producer did not dispatch an effect.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from framework.batch.job_store import current_job_claim, lock_processing_claim_in_session
from framework.database.connection import get_async_session
from framework.database.migration_models import ForegroundApprovalCheckpoint
from framework.services.response_write_fences import WriterIntentTarget, capture_current_writer_in_session

StepPhase = Literal["prepared", "tool_dispatching", "tool_complete", "model_dispatching"]


class ForegroundStepRecovery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[1] = 1
    phase: StepPhase
    issuer: dict[str, Any]
    claim_generation: int = Field(ge=1)
    # Every committed adoption is retained, even if its Redis CAS never ran.
    generations: list[int] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def validate_lineage(self):
        if (
            any(type(value) is not int or value < 1 for value in self.generations)
            or self.generations != sorted(set(self.generations))
            or self.issuer.get("generation") != self.generations[-1]
        ):
            raise ValueError("Foreground recovery requires its exact bounded root lineage")
        return self


async def advance_foreground_step(job_id: str, *, phase: StepPhase) -> None:
    """Commit before dispatch, or after the tool's canonical result has applied.

    Both the actual root and the exact live worker claim fence the transition;
    a delayed predecessor cannot certify a successor's step.
    """
    claim = current_job_claim()
    if claim is None or claim.job_id != job_id:
        raise PermissionError("Foreground step requires its exact worker claim")
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    if lease is None or lease.run_id is None:
        raise PermissionError("Foreground step requires its actual root owner")
    async with get_async_session() as session, session.begin():
        await lock_processing_claim_in_session(session, claim)
        issuer = await capture_current_writer_in_session(
            session,
            WriterIntentTarget(
                kind="scope", conversation_id=lease.authority.conversation_id, call_id=lease.root_call_id
            ),
        )
        saved = await session.get(ForegroundApprovalCheckpoint, job_id, with_for_update=True)
        if saved is None or saved.run_id != lease.run_id:
            raise PermissionError("Foreground step checkpoint is unavailable")
        if saved.step_recovery is None:
            return  # Existing v1 successors keep their refusal-on-interruption contract.
        step = ForegroundStepRecovery.model_validate(saved.step_recovery)
        if step.issuer != issuer.root_payload() or step.claim_generation != claim.generation:
            raise PermissionError("Foreground step producer was replaced")
        allowed = {
            "tool_dispatching": {"prepared"},
            "tool_complete": {"prepared", "tool_dispatching", "tool_complete"},
            "model_dispatching": {"tool_complete"},
        }
        if step.phase not in allowed.get(phase, set()):
            raise PermissionError("Foreground step cannot repeat a dispatched operation")
        saved.step_recovery = step.model_copy(update={"phase": phase}).model_dump(mode="json")
