"""Transfer the response writer across foreground approvals and continuations."""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa

from agentflow_core.config.settings import settings
from agentflow_core.database.job_control import job_claim
from agentflow_core.database.job_control.job_claim_fence import lock_job_claim_row
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import (
    ApprovalDispatchWait,
    ArtifactInstance,
    BatchJob,
    ForegroundApprovalCheckpoint,
    ForegroundContinuation,
)
from agentflow_core.database.response_write_fences import (
    RUN_WRITER_KEY,
    _lock_live_root,
    _lost,
    _run_fence,
    lock_current_processing_claim_in_session,
    register_root_writer_in_session,
)
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.foreground_step_recovery import ForegroundStepRecovery
from agentflow_core.models.approval_models import ApprovalRequest, ApprovalStatus
from agentflow_core.utils.canonical_json import canonical_json_bytes


async def park_root_writer_for_approval_in_session(session: Any, job_id: str) -> str:
    """Seal a drained root producer against its exact previously admitted checkpoint.

    This is deliberately separate from terminal finalization: a parked root has
    no new writer until its approved job installs the single successor below.
    """

    lease = current_root_turn()
    if lease is None or lease.run_id is None:
        raise _lost("Foreground approval parking requires its actual root owner")
    lease.check()
    claim = await lock_current_processing_claim_in_session(session)
    await _lock_live_root(session, lease.authority)
    row, fence = await _run_fence(session, lease.run_id, exclusive=True)
    saved = await session.get(ForegroundApprovalCheckpoint, job_id, with_for_update=True)
    wait = await session.get(ApprovalDispatchWait, job_id, with_for_update=True)
    job = await session.get(BatchJob, job_id, with_for_update=True)
    if (
        saved is None
        or wait is None
        or job is None
        or saved.run_id != lease.run_id
        or saved.parked_at is not None
        or saved.started_at is not None
        or wait.protocol != "foreground_v1"
        or wait.root_call_id != row["root_call_id"]
        or job.status != "queued"
        or job.created_by_user_id != row["user_id"]
        or not isinstance(job.job_metadata, dict)
        or job.job_metadata.get("operation") != "foreground_approval"
        or not isinstance(job.job_metadata.get("config"), dict)
        or job.job_metadata["config"].get("conversation_id") != row["conversation_id"]
        or job.job_metadata["config"].get("root_call_id") != row["root_call_id"]
        or job.job_metadata["config"].get("approval_wait_id") != wait.approval_id
        or row["status"] not in {"running", "waiting_for_user"}
        or fence["sealed"]
        or fence["revoked_response_root_call_ids"]
        or fence["response_root_call_ids"] != [row["root_call_id"]]
        or canonical_json_bytes(fence) != canonical_json_bytes(saved.original_writer)
        or fence["issuer"].get("owner_id") != str(lease.authority.owner_id)
        or fence["issuer"].get("generation") != lease.authority.generation
        or fence["issuer"].get("attempt_id") != lease.authority.attempt_id
        or saved.predecessor_job_id
        != (claim.job_id if claim is not None and claim.operation == "foreground_approval" else None)
        or saved.checkpoint.get("source_continuation_job_id")
        != (claim.job_id if claim is not None and claim.operation == "foreground_continuation" else None)
    ):
        raise _lost("Foreground approval does not identify this drained producer")
    if claim is not None and claim.operation == "foreground_continuation":
        source = await session.get(ForegroundContinuation, lease.run_id, with_for_update=True)
        if (
            source is None
            or source.job_id != claim.job_id
            or source.phase != "model_dispatching"
            or source.issuer != fence["issuer"]
        ):
            raise _lost("Foreground approval lost its exact continued root predecessor")
    await session.execute(
        sa.text("""
        UPDATE conversation_runs SET status='waiting_for_user', updated_at=now(),
            extra_metadata=jsonb_set(extra_metadata, ARRAY[:key,'sealed'], 'true'::jsonb)
        WHERE id=:run_id
        """),
        {"run_id": lease.run_id, "key": RUN_WRITER_KEY},
    )
    # Both stamps are database times in the same transaction as the producer seal.
    saved.parked_at = sa.func.clock_timestamp()
    wait.parked_at = sa.func.clock_timestamp()
    return wait.approval_id


async def resume_root_writer_for_approval_in_session(session: Any, authority: Any, run_id: str, job_id: str) -> str:
    """Install one claimed approval successor after all old admitted intents drain.

    Historical started checkpoints stay unknown. New workers may certify an
    undispatched step; only that positive evidence permits a later claimant.
    """

    claim = job_claim.current_job_claim()
    if claim is None or claim.job_id != job_id:
        raise _lost("Foreground approval resume requires its exact processing claim")
    await job_claim.lock_processing_claim_in_session(session, claim)
    job = await lock_job_claim_row(session, job_id)
    row, fence = await _run_fence(session, run_id, exclusive=True)
    saved = await session.get(ForegroundApprovalCheckpoint, job_id, with_for_update=True)
    wait = await session.get(ApprovalDispatchWait, job_id, with_for_update=True)
    config = job["metadata"].get("config") if isinstance(job["metadata"], dict) else None
    step = (
        ForegroundStepRecovery.model_validate(saved.step_recovery)
        if saved is not None and saved.step_recovery is not None
        else None
    )
    recovering = saved is not None and saved.started_at is not None
    if recovering:
        if step is None:
            raise _lost("Foreground approval has no unstarted parked successor")
        if (
            step.phase not in {"prepared", "tool_complete"}
            or step.issuer != fence["issuer"]
            or step.claim_generation >= claim.generation
            or authority.generation <= step.generations[-1]
            or len(step.generations) >= 4
            or row["status"] != "running"
            or fence["sealed"]
        ):
            raise _lost("Foreground step has no positively recoverable successor")
    elif (
        row["status"] != "waiting_for_user"
        or saved is None
        or canonical_json_bytes(fence) != canonical_json_bytes({**saved.original_writer, "sealed": True})
    ):
        raise _lost("Foreground approval has no unstarted parked successor")
    if (
        saved is None
        or wait is None
        or saved.run_id != run_id
        or saved.parked_at is None
        or wait.protocol != "foreground_v1"
        or row["conversation_id"] != authority.conversation_id
        or not isinstance(config, dict)
        or job["metadata"].get("operation") != "foreground_approval"
        or config.get("approval_wait_id") != wait.approval_id
        or config.get("conversation_id") != row["conversation_id"]
        or config.get("root_call_id") != row["root_call_id"]
        or fence["revoked_response_root_call_ids"]
    ):
        raise _lost("Foreground approval has no unstarted parked successor")
    request = ApprovalRequest.model_validate_json(canonical_json_bytes(wait.request))
    if (
        request.dispatch_wait_job_id != job_id
        or request.id != wait.approval_id
        or request.user_id != row["user_id"]
        or request.conversation_id != row["conversation_id"]
        or request.call_id != config.get("tool_call_id")
        or job["created_by_user_id"] != row["user_id"]
    ):
        raise _lost("Foreground approval recipient or dispatch binding changed")
    status = await session.scalar(
        sa.select(ArtifactInstance.state["status"].astext).where(
            ArtifactInstance.id == wait.approval_id, ArtifactInstance.artifact_type == "approval_request"
        )
    )
    if status not in {item.value for item in ApprovalStatus if item != ApprovalStatus.PENDING}:
        raise _lost("Foreground approval has no durable decision")
    pending = await session.scalar(
        sa.text("""
        SELECT EXISTS (SELECT 1 FROM persistence_outbox
            WHERE payload->'writer'->>'run_id'=:run_id)
        """),
        {"run_id": run_id},
    )
    if pending:
        raise BackgroundTurnDeferred("Foreground approval is draining its original persistence intents")
    await session.execute(
        sa.text("""
        UPDATE conversation_runs SET status='running', root_turn_generation=:generation,
            extra_metadata=extra_metadata-:key, updated_at=now()
        WHERE id=:run_id
        """),
        {"run_id": run_id, "generation": authority.generation, "key": RUN_WRITER_KEY},
    )
    await register_root_writer_in_session(session, authority, run_id, row["root_call_id"])
    if not recovering:
        saved.started_at = sa.func.clock_timestamp()
    capture = settings.AGENTFLOW_FOREGROUND_STEP_RECOVERY_ENABLED and saved.checkpoint.get("kind") == "agent_tool"
    if recovering or capture:
        _updated, new_fence = await _run_fence(session, run_id)
        saved.step_recovery = ForegroundStepRecovery(
            phase=step.phase if step is not None else "prepared",
            issuer=new_fence["issuer"],
            claim_generation=claim.generation,
            generations=[
                *(step.generations if step is not None else [fence["issuer"]["generation"]]),
                authority.generation,
            ],
        ).model_dump(mode="json")
    await session.execute(
        sa.text("""
        UPDATE batch_jobs SET metadata=jsonb_set(metadata, '{config,stale_recovery_policy}', CAST(:policy AS jsonb))
        WHERE id=:job_id
        """),
        {"job_id": job_id, "policy": json.dumps("retry" if saved.step_recovery is not None else "fail")},
    )
    return row["root_call_id"]


async def resume_root_writer_for_continuation_in_session(session: Any, authority: Any, run_id: str, job_id: str) -> str:
    """Adopt only the exact positive join under an expired predecessor and claimed recovery ticket."""

    claim = job_claim.current_job_claim()
    if claim is None or claim.job_id != job_id or claim.operation != "foreground_continuation":
        raise _lost("Foreground continuation requires its exact recovery claim")
    await job_claim.lock_processing_claim_in_session(session, claim)
    job = await lock_job_claim_row(session, job_id)
    row, fence = await _run_fence(session, run_id, exclusive=True)
    saved = await session.get(ForegroundContinuation, run_id, with_for_update=True)
    config = job["metadata"].get("config", {})
    if (
        saved is None
        or saved.job_id != job_id
        or saved.phase != "joined"
        or saved.issuer != fence["issuer"]
        or saved.generations[-1] != row["root_turn_generation"]
        or authority.generation != row["root_turn_generation"] + 1
        or len(saved.generations) >= 4
        or row["status"] != "running"
        or row["conversation_id"] != authority.conversation_id
        or fence["sealed"]
        or fence["revoked_response_root_call_ids"]
        or fence["response_root_call_ids"] != [row["root_call_id"]]
        or job["created_by_user_id"] != row["user_id"]
        or config.get("run_id") != run_id
        or config.get("conversation_id") != authority.conversation_id
        or config.get("root_call_id") != row["root_call_id"]
    ):
        raise _lost("Foreground continuation has no positively recoverable join")
    pending = await session.scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM persistence_outbox WHERE payload->'writer'->>'run_id'=:run_id)"),
        {"run_id": run_id},
    )
    if pending:
        raise BackgroundTurnDeferred("Foreground continuation is draining its predecessor's persistence intents")
    await session.execute(
        sa.text("""
        UPDATE conversation_runs SET root_turn_generation=:generation,
            extra_metadata=extra_metadata-:key, updated_at=now()
        WHERE id=:run_id
        """),
        {"run_id": run_id, "generation": authority.generation, "key": RUN_WRITER_KEY},
    )
    await register_root_writer_in_session(session, authority, run_id, row["root_call_id"])
    _updated, adopted = await _run_fence(session, run_id)
    saved.issuer = adopted["issuer"]
    saved.generations = [*saved.generations, authority.generation]
    # Preparation itself may dispatch providers. No crash in it is safe to retry.
    saved.phase = "model_dispatching"
    return row["root_call_id"]
