"""Positive phase evidence for the existing single approved foreground step.

Transcript bodies remain in conversation parts. Absence of this record never
proves an old producer did not dispatch an effect.
"""

from typing import TYPE_CHECKING

from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.job_control.job_claim import current_job_claim, lock_processing_claim_in_session
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import ForegroundApprovalCheckpoint
from agentflow_core.database.outbox_contract import WriterIntentTarget
from agentflow_core.database.response_write_fences import capture_current_writer_in_session
from agentflow_core.execution.foreground_step_recovery import ForegroundStepRecovery, StepPhase

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def advance_foreground_step(job_id: str, *, phase: StepPhase, session: "AsyncSession | None" = None) -> None:
    """Commit before dispatch, or after the tool's canonical result has applied.

    Both the actual root and the exact live worker claim fence the transition;
    a delayed predecessor cannot certify a successor's step. A caller that passes
    ``session`` joins its open transaction and owns the commit that certifies the step.
    """
    claim = current_job_claim()
    if claim is None or claim.job_id != job_id:
        raise PermissionError("Foreground step requires its exact worker claim")

    lease = current_root_turn()
    if lease is None or lease.run_id is None:
        raise PermissionError("Foreground step requires its actual root owner")
    async with tenant_write_scope(session) as write_session:
        await lock_processing_claim_in_session(write_session, claim)
        issuer = await capture_current_writer_in_session(
            write_session,
            WriterIntentTarget(
                kind="scope", conversation_id=lease.authority.conversation_id, call_id=lease.root_call_id
            ),
        )
        saved = await write_session.get(ForegroundApprovalCheckpoint, job_id, with_for_update=True)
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
