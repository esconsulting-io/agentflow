"""Private response scopes of the current PostgreSQL root owner and actual claimed producers.

These records are execution authority, not client options. Delayed intents retain
only their admitted issuer; replay never installs a live root lease.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.approval_dispatch_queries import foreground_successor_query
from agentflow_core.database.base import compare_variant_group
from agentflow_core.database.connection import require_canonical_tenant_session, resolved_tenant_name
from agentflow_core.database.job_control import job_claim
from agentflow_core.database.job_control.job_claim_fence import (
    fence_active_job_claim_in_session,
    lock_job_claim_row,
    require_claim_row,
)
from agentflow_core.database.job_control.job_identity import (
    is_internal_wake_operation,
)
from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnAuthority,
    RootTurnAuthorityUnavailable,
    current_root_turn,
    fence_root_turn_transaction,
)
from agentflow_core.database.outbox_contract import WriterIntentTarget
from agentflow_core.execution_contract import (
    RootTurnAuthorityLost,
    build_terminal_agent_text_part_id,
)
from agentflow_core.utils.canonical_json import canonical_json_bytes
from agentflow_core.utils.validation import is_exact_str

if TYPE_CHECKING:
    from agentflow_core.database.job_control.job_claim import BatchJobOwnership

RUN_WRITER_KEY = "_writer_fence"
JOB_INTENTS_KEY = "_writer_intents"
PRIVATE_WRITER_METADATA_KEYS = frozenset({RUN_WRITER_KEY, JOB_INTENTS_KEY})


class WriterIssuer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal[1] = 1
    tenant_name: str
    conversation_id: str
    run_id: str
    actor_id: str
    response_root_call_id: str
    owner_id: UUID
    generation: int = Field(ge=1)
    attempt_id: str
    target: WriterIntentTarget
    job_id: str | None = None
    job_token: UUID | None = None
    job_generation: int | None = Field(default=None, ge=1)
    job_owner_id: str | None = None
    job_request_call_id: str | None = None

    def to_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json")

    @classmethod
    def from_payload(cls, value: Any) -> WriterIssuer:
        result = cls.model_validate_json(canonical_json_bytes(value), strict=True)
        if canonical_json_bytes(value) != canonical_json_bytes(result.to_payload()):
            raise ValueError("Writer issuer is not an exact serialized record")
        result.require_identity()
        return result

    def require_identity(self) -> None:
        for text in (
            self.tenant_name,
            self.conversation_id,
            self.run_id,
            self.actor_id,
            self.response_root_call_id,
            self.attempt_id,
        ):
            _identity(text)
        job_fields = (self.job_id, self.job_token, self.job_generation, self.job_owner_id, self.job_request_call_id)
        if any(value is not None for value in job_fields) and not all(value is not None for value in job_fields):
            raise ValueError("A claimed writer requires its complete actual claim")
        if self.job_id is not None:
            _identity(self.job_id)
            _identity(self.job_owner_id)
            _identity(self.job_request_call_id)

    def root_payload(self) -> dict[str, object]:
        payload = self.to_payload()
        return {
            key: payload[key]
            for key in ("tenant_name", "conversation_id", "run_id", "actor_id", "owner_id", "generation", "attempt_id")
        }

    def claim_key(self) -> str:
        if self.job_token is None or self.job_generation is None:
            raise ValueError("Root issuers do not have a claim phase")
        return f"{self.job_generation}:{self.job_token}"


_response_root: ContextVar[str | None] = ContextVar("response_writer_root", default=None)
_replayed_writer: ContextVar[tuple[Any, Any, WriterIssuer] | None] = ContextVar("replayed_writer", default=None)


def _identity(value: Any) -> str:
    if not is_exact_str(value) or len(value) > 255:
        raise ValueError("Writer identity must be an exact nonempty bounded string")
    return value


def _lost(message: str):

    return RootTurnAuthorityLost(message)


def public_writer_metadata(metadata: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in metadata.items() if key not in PRIVATE_WRITER_METADATA_KEYS}


async def register_root_writer_in_session(session: Any, authority: Any, run_id: str, root_call_id: str) -> None:
    """The actual lease acquisition transaction establishes the immutable run issuer."""
    _identity(root_call_id)
    actor_id = await session.scalar(
        sa.text("SELECT user_id FROM conversation_runs WHERE id=:run_id"), {"run_id": run_id}
    )
    _identity(actor_id)
    issuer = {
        "actor_id": actor_id,
        "tenant_name": authority.tenant_name,
        "conversation_id": authority.conversation_id,
        "run_id": run_id,
        "owner_id": str(authority.owner_id),
        "generation": authority.generation,
        "attempt_id": authority.attempt_id,
    }
    fence = {
        "version": 1,
        "issuer": issuer,
        "response_root_call_ids": [root_call_id],
        "response_cancellation_handles": {root_call_id: root_call_id},
        "response_stops": {},
        "revoked_response_root_call_ids": [],
        "sealed": False,
    }
    result = await session.execute(
        sa.text("""
        UPDATE conversation_runs
        SET extra_metadata=jsonb_set(extra_metadata, ARRAY[:key], CAST(:fence AS jsonb), true)
        WHERE id=:run_id AND conversation_id=:conversation_id
          AND root_call_id=:root_call_id AND root_turn_generation=:generation
          AND status IN ('queued','running') AND NOT (extra_metadata ? :key)
        RETURNING id
    """),
        {
            "key": RUN_WRITER_KEY,
            "fence": canonical_json_bytes(fence).decode(),
            "run_id": run_id,
            "conversation_id": authority.conversation_id,
            "root_call_id": root_call_id,
            "generation": authority.generation,
        },
    )
    if result.scalar_one_or_none() is None:
        raise _lost("Root run has no fresh server-issued writer binding")


async def _run_fence(session: Any, run_id: str, *, exclusive: bool = False) -> tuple[Any, dict[str, Any]]:
    row = (
        (
            await session.execute(
                sa.text(
                    "SELECT id, conversation_id, root_call_id, root_turn_generation, user_id, status, extra_metadata "
                    "FROM conversation_runs WHERE id=:run_id FOR UPDATE"
                    if exclusive
                    else "SELECT id, conversation_id, root_call_id, root_turn_generation, user_id, status, "
                    "extra_metadata FROM conversation_runs WHERE id=:run_id FOR SHARE"
                ),
                {"run_id": run_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return _parsed_run_fence(row)


async def lock_current_processing_claim_in_session(session: Any) -> BatchJobOwnership | None:
    """Hold the current job claim through this write when a background worker owns it."""
    claim = job_claim.current_job_claim()
    if claim is not None:
        await job_claim.lock_processing_claim_in_session(session, claim)
    return claim


def _parsed_run_fence(row: Any) -> tuple[Any, dict[str, Any]]:
    """Use the same exact metadata contract for individual and already-batched locked rows."""
    if row is None or not isinstance(row["extra_metadata"], dict):
        raise _lost("Writer run is unavailable")
    fence = row["extra_metadata"].get(RUN_WRITER_KEY)
    if (
        not isinstance(fence, dict)
        or set(fence)
        != {
            "version",
            "issuer",
            "response_root_call_ids",
            "response_cancellation_handles",
            "response_stops",
            "revoked_response_root_call_ids",
            "sealed",
        }
        or type(fence["version"]) is not int
        or fence["version"] != 1
        or type(fence["sealed"]) is not bool
        or not isinstance(fence["issuer"], dict)
    ):
        raise _lost("Writer run lacks its immutable issuer")
    for key in ("response_root_call_ids", "revoked_response_root_call_ids"):
        values = fence[key]
        if not isinstance(values, list) or (key == "response_root_call_ids" and not values):
            raise _lost("Writer response scopes are malformed")
        if any(not is_exact_str(value) for value in values):
            raise _lost("Writer response scope identity is malformed")
        if len(values) != len(set(values)):
            raise _lost("Writer response scopes contain duplicates")
    if len(fence["response_root_call_ids"]) > 4 or not set(fence["revoked_response_root_call_ids"]).issubset(
        fence["response_root_call_ids"]
    ):
        raise _lost("Writer response scope set exceeds its admitted bounds")
    handles = fence["response_cancellation_handles"]
    stops = fence["response_stops"]
    if (
        not isinstance(handles, dict)
        or set(handles) != set(fence["response_root_call_ids"])
        or any(not is_exact_str(value) for value in handles.values())
        or len(set(handles.values())) != len(handles)
        or not isinstance(stops, dict)
        or not set(stops).issubset(fence["revoked_response_root_call_ids"])
    ):
        raise _lost("Writer response cancellation bindings are malformed")
    return row, fence


async def _target_hint(session: Any, target: WriterIntentTarget) -> WriterIntentTarget:
    if target.kind != "execution_part":
        _identity(target.conversation_id)
        if target.kind != "scope":
            _identity(target.call_id)
        if target.root_call_id is not None:
            _identity(target.root_call_id)
        return target
    _identity(target.part_id)
    row = (
        (
            await session.execute(
                sa.text("""
        SELECT conversation_id, call_id, root_call_id FROM conversation_parts WHERE id=:part_id
    """),
                {"part_id": target.part_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise _lost("Protected completion has no persisted request")
    resolved = target.model_copy(
        update={
            "conversation_id": row["conversation_id"],
            "call_id": row["call_id"],
            "root_call_id": row["root_call_id"],
        }
    )
    for key in ("conversation_id", "call_id", "root_call_id"):
        if getattr(target, key) is not None and getattr(target, key) != getattr(resolved, key):
            raise _lost("Protected completion target changed")
    return resolved


def _claim_matches(row: Any, issuer: WriterIssuer) -> bool:
    return (
        row["status"] == "processing"
        and row["claim_token"] == issuer.job_token
        and row["claim_generation"] == issuer.job_generation
        and row["claim_owner_id"] == issuer.job_owner_id
        and row["live"] is True
    )


def _require_scheduling_claim(row: Any, claim: BatchJobOwnership, conversation_id: str) -> None:

    message = "The scheduling job no longer owns this conversation operation"
    metadata = row["metadata"]
    config = metadata.get("config") if isinstance(metadata, dict) else None
    if (
        not isinstance(metadata, dict)
        or not is_internal_wake_operation(metadata.get("operation"))
        or not isinstance(config, dict)
        or config.get("conversation_id") != conversation_id
    ):
        raise _lost(message)
    require_claim_row(row, claim, message)


def _is_cancelled_terminal_intent(issuer: WriterIssuer) -> bool:
    """A durable cancelled run authorizes only its pre-admitted empty root marker."""
    target = issuer.target
    expected = build_terminal_agent_text_part_id(issuer.conversation_id, issuer.response_root_call_id, "cancelled")
    return (
        issuer.job_id is None
        and target.kind == "text"
        and target.part_id == expected
        and target.call_id == issuer.response_root_call_id
        and target.parent_call_id is None
    )


def _check_scope(row: Any, fence: dict[str, Any], issuer: WriterIssuer) -> None:
    if (
        (row["status"] == "cancelled" and not _is_cancelled_terminal_intent(issuer))
        or issuer.tenant_name != resolved_tenant_name()
        or row["conversation_id"] != issuer.conversation_id
        or row["user_id"] != issuer.actor_id
        or row["root_turn_generation"] != issuer.generation
        or canonical_json_bytes(fence["issuer"]) != canonical_json_bytes(issuer.root_payload())
        or issuer.response_root_call_id not in fence["response_root_call_ids"]
        or issuer.response_root_call_id in fence["revoked_response_root_call_ids"]
    ):
        raise _lost("Conversation response writer is revoked or belongs to another issuer")


async def _lock_live_root(session: Any, authority: Any) -> None:

    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    if session.info.get("root_turn_fence") != (transaction, authority):
        await fence_root_turn_transaction(session, authority)
        transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
        session.info["root_turn_fence"] = (transaction, authority)


async def _live_root(session: Any, issuer: WriterIssuer) -> None:

    await _lock_live_root(
        session,
        RootTurnAuthority(
            issuer.conversation_id, issuer.owner_id, issuer.generation, issuer.attempt_id, issuer.tenant_name
        ),
    )


async def capture_current_writer_in_session(session: Any, target: WriterIntentTarget) -> WriterIssuer:
    """Validate the actual producer before inserting a protected intent; retain locks through commit."""

    if _replayed_writer.get() is not None:
        raise _lost("Replaying an admitted intent cannot issue a new protected intent")
    lease = current_root_turn()
    claim = job_claim.current_job_claim()
    job = await lock_job_claim_row(session, claim.job_id) if claim is not None else None
    if claim is not None and lease is not None:
        if job is None:
            raise _lost("Claimed conversation writer is unavailable")
        metadata = job["metadata"]
        if not isinstance(metadata, dict) or metadata.get("operation") not in {"tool_async", "sub_agent_async"}:
            _require_scheduling_claim(job, claim, lease.authority.conversation_id)
            claim = None
            job = None
    resolved = await _target_hint(session, target)
    if claim is not None:
        if job is None:
            raise _lost("Claimed conversation writer is unavailable")
        config = job["metadata"].get("config") if isinstance(job["metadata"], dict) else None
        if not isinstance(config, dict):
            raise _lost("Claimed writer lacks its admitted execution")
        request = (
            (
                await session.execute(
                    sa.text("""
            SELECT conversation_id, call_id, root_call_id FROM conversation_parts
            WHERE conversation_id=:conversation_id AND call_id=:call_id
              AND part_type IN ('tool_request','sub_agent_request') AND replaced_at IS NULL
        """),
                    {"conversation_id": config.get("conversation_id"), "call_id": config.get("tool_call_id")},
                )
            )
            .mappings()
            .one_or_none()
        )
        if request is None or request["conversation_id"] != resolved.conversation_id:
            raise _lost("Claimed writer is not bound to this persisted request")
        response_root = request["root_call_id"]
        if resolved.kind == "scope":
            resolved = resolved.model_copy(update={"call_id": request["call_id"], "root_call_id": response_root})
        run_id = await session.scalar(
            sa.text("""
            SELECT id FROM conversation_runs WHERE conversation_id=:conversation_id
              AND extra_metadata->:key->'response_root_call_ids' ? :root_call_id
        """),
            {"conversation_id": resolved.conversation_id, "key": RUN_WRITER_KEY, "root_call_id": response_root},
        )
        if run_id is None:
            raise _lost("Claimed request has no admitted response owner")
        row, fence = await _run_fence(session, run_id)
        issuer = WriterIssuer(
            **{**fence["issuer"], "owner_id": UUID(fence["issuer"]["owner_id"])},
            response_root_call_id=response_root,
            target=resolved,
            job_id=claim.job_id,
            job_token=claim.token,
            job_generation=claim.generation,
            job_owner_id=claim.owner_id,
            job_request_call_id=request["call_id"],
        )
        if not _claim_matches(job, issuer):
            raise _lost("Claimed writer expired or was replaced")
    else:
        if lease is None or lease.run_id is None or lease.root_call_id is None:
            raise _lost("Persisted generated output requires its actual root owner")
        lease.check()
        response_root = _response_root.get() or lease.root_call_id
        await _lock_live_root(session, lease.authority)
        row, fence = await _run_fence(session, lease.run_id)
        actor_id = row["user_id"]
        issuer = WriterIssuer(
            tenant_name=lease.authority.tenant_name,
            conversation_id=lease.authority.conversation_id,
            run_id=lease.run_id,
            actor_id=actor_id,
            response_root_call_id=response_root,
            owner_id=lease.authority.owner_id,
            generation=lease.authority.generation,
            attempt_id=lease.authority.attempt_id,
            target=resolved,
        )
        if fence["sealed"] or row["status"] not in {"queued", "running", "waiting_for_user"}:
            raise _lost("A settled root cannot issue a new generated write")
    if row["status"] == "failed" and not fence["sealed"]:
        raise _lost("An unsealed failed producer cannot admit a new generated write")
    issuer.require_identity()
    _check_scope(row, fence, issuer)
    if issuer.job_id is not None:
        await _require_claim_target(session, issuer)
    if resolved.conversation_id != issuer.conversation_id or (
        resolved.root_call_id is not None and resolved.root_call_id != issuer.response_root_call_id
    ):
        raise _lost("Protected intent targets another response")
    return issuer


async def guard_root_memory_checkpoint_source_in_session(
    session: Any, issuer_payload: Any, *, scope_partition_key: str | None
) -> WriterIssuer:
    """Lock and validate the exact live or normally completed root checkpoint owner.

    Lock order is lease, exact Run, then conversation. This authority is limited
    to the source-bound root checkpoint transaction; it does not install a
    generated-writer context or authorize child/scoped writes.
    """
    await require_canonical_tenant_session(session)
    issuer = WriterIssuer.from_payload(issuer_payload)
    if issuer.job_id is not None or issuer.tenant_name != resolved_tenant_name():
        raise _lost("Only the exact root owner may persist a root checkpoint")
    lease = (
        (
            await session.execute(
                sa.text("""
            SELECT conversation_id, owner_id, generation, attempt_id,
                   expires_at > clock_timestamp() AS live
            FROM conversation_root_turn_leases
            WHERE conversation_id = :conversation_id
            FOR SHARE
            """),
                {"conversation_id": issuer.conversation_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if lease is None or lease["generation"] != issuer.generation:
        raise _lost("Root checkpoint owner generation is no longer current")

    run, fence = await _run_fence(session, issuer.run_id, exclusive=True)
    if (
        run["conversation_id"] != issuer.conversation_id
        or run["user_id"] != issuer.actor_id
        or run["root_turn_generation"] != issuer.generation
        or canonical_json_bytes(fence["issuer"]) != canonical_json_bytes(issuer.root_payload())
        or issuer.response_root_call_id not in fence["response_root_call_ids"]
        or issuer.response_root_call_id in fence["revoked_response_root_call_ids"]
    ):
        raise _lost("Root checkpoint source no longer belongs to its original response")

    live_owner = (
        lease["owner_id"] == issuer.owner_id
        and lease["attempt_id"] == issuer.attempt_id
        and lease["live"] is True
        and (
            (run["status"] in {"queued", "running", "waiting_for_user"} and fence["sealed"] is False)
            or (run["status"] == "completed" and fence["sealed"] is True)
        )
    )
    completed_owner = (
        lease["owner_id"] is None
        and lease["attempt_id"] is None
        and run["status"] == "completed"
        and fence["sealed"] is True
    )
    if not (live_owner or completed_owner):
        raise _lost("Root checkpoint owner is neither live nor normally completed and released")

    revoked_roots = fence["revoked_response_root_call_ids"]
    if revoked_roots:
        remaining_roots = [root for root in fence["response_root_call_ids"] if root not in revoked_roots]
        selected_root = remaining_roots[0] if len(remaining_roots) == 1 else None
    else:
        selected_root = run["root_call_id"]
    if selected_root is None or issuer.response_root_call_id != selected_root:
        raise _lost("Root checkpoint response is not the selected response for this Run")

    conversation = await session.execute(
        sa.text(
            "SELECT id FROM conversations WHERE id = :conversation_id "
            "AND scope_partition_key IS NOT DISTINCT FROM :scope_partition_key FOR UPDATE"
        ),
        {"conversation_id": issuer.conversation_id, "scope_partition_key": scope_partition_key},
    )
    if conversation.first() is None:
        raise _lost("Root checkpoint conversation is unavailable")
    return issuer


def _intent_groups(metadata: Any) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        raise _lost("Claimed writer metadata is malformed")
    groups = metadata.get(JOB_INTENTS_KEY, {})
    if not isinstance(groups, dict):
        raise _lost("Claimed writer pending-intent registry is malformed")
    return groups


async def _save_groups(session: Any, job_id: str, groups: dict[str, Any]) -> None:
    # Only outstanding rows are retained; the final acknowledgement removes the phase entry.
    await session.execute(
        sa.text("""
        UPDATE batch_jobs SET metadata = CASE WHEN CAST(:groups AS jsonb) = '{}'::jsonb
            THEN metadata - :key
            ELSE jsonb_set(metadata, ARRAY[:key], CAST(:groups AS jsonb), true) END
        WHERE id=:job_id
    """),
        {"job_id": job_id, "key": JOB_INTENTS_KEY, "groups": canonical_json_bytes(groups).decode()},
    )


async def register_writer_intent_in_session(session: Any, issuer: WriterIssuer, outbox_id: str) -> None:
    _identity(outbox_id)
    if issuer.job_id is None:
        return
    job = await lock_job_claim_row(session, issuer.job_id)
    if not _claim_matches(job, issuer):
        raise _lost("Only the current producer may register a durable intent")
    groups = dict(_intent_groups(job["metadata"]))
    key = issuer.claim_key()
    group = groups.get(key)
    if group is None:
        group = {
            "owner_id": issuer.job_owner_id,
            "generation": issuer.job_generation,
            "sealed": False,
            "outcome": None,
            "outbox_ids": [],
        }
    if (
        not isinstance(group, dict)
        or group.get("sealed") is not False
        or group.get("owner_id") != issuer.job_owner_id
        or group.get("generation") != issuer.job_generation
        or not isinstance(group.get("outbox_ids"), list)
    ):
        raise _lost("A closed producer phase cannot register new intents")
    if outbox_id in group["outbox_ids"]:
        raise _lost("Intent was already registered")
    groups[key] = {**group, "outbox_ids": [*group["outbox_ids"], outbox_id]}
    await _save_groups(session, issuer.job_id, groups)


async def release_writer_intent_in_session(session: Any, issuer: WriterIssuer, outbox_id: str) -> None:
    if issuer.job_id is None:
        return
    job = await lock_job_claim_row(session, issuer.job_id)
    groups = dict(_intent_groups(job["metadata"]))
    key = issuer.claim_key()
    group = groups.get(key)
    if not isinstance(group, dict) or outbox_id not in group.get("outbox_ids", []):
        raise _lost("Acknowledged intent has no registered producer")
    remaining = [value for value in group["outbox_ids"] if value != outbox_id]
    if remaining:
        groups[key] = {**group, "outbox_ids": remaining}
    else:
        groups.pop(key)
    await _save_groups(session, issuer.job_id, groups)


async def seal_job_writer_in_session(session: Any, ownership: Any, *, outcome: str) -> None:
    """Called only after actual producer close/drain, before its fenced normal phase transition."""
    if outcome not in {"completed", "failed", "parked", "deferred"}:
        raise ValueError("Only a normal producer phase can seal its admitted intents")
    job = await lock_job_claim_row(session, ownership.job_id)
    if (
        job["status"] != "processing"
        or job["claim_token"] != ownership.token
        or job["claim_generation"] != ownership.generation
        or job["claim_owner_id"] != ownership.owner_id
        or job["live"] is not True
    ):
        raise _lost("An expired or replaced producer cannot seal intents")
    groups = dict(_intent_groups(job["metadata"]))
    key = f"{ownership.generation}:{ownership.token}"
    group = groups.get(key)
    if group is None:
        return
    if (
        not isinstance(group, dict)
        or group.get("owner_id") != ownership.owner_id
        or group.get("generation") != ownership.generation
        or not isinstance(group.get("outbox_ids"), list)
        or not group["outbox_ids"]
    ):
        raise _lost("Pending producer intent identity is malformed")
    groups[key] = {**group, "sealed": True, "outcome": outcome}
    await _save_groups(session, ownership.job_id, groups)


@asynccontextmanager
async def guard_saved_writer_in_session(
    session: Any, issuer: WriterIssuer, target: WriterIntentTarget, *, outbox_id: str
) -> AsyncIterator[None]:
    """Validate a saved issuer without installing a live lease; C then locks/rechecks the stored row."""
    issuer.require_identity()
    if issuer.target.kind == "scope":
        raise _lost("A general owner fence is not a saved mutation intent")
    _identity(outbox_id)
    job = await lock_job_claim_row(session, issuer.job_id) if issuer.job_id is not None else None
    # A root replay checks the lease before the run row to retain the global lock order.
    # A normally sealed root no longer holds its lease; the immutable run record is its proof.
    live_failure = None
    if job is None:
        hint = await session.scalar(
            sa.text("SELECT extra_metadata FROM conversation_runs WHERE id=:id"), {"id": issuer.run_id}
        )
        hinted_fence = hint.get(RUN_WRITER_KEY) if isinstance(hint, dict) else None
        if not isinstance(hinted_fence, dict) or hinted_fence.get("sealed") is not True:
            try:
                await _live_root(session, issuer)
            except RootTurnAuthorityLost as exc:
                live_failure = exc
    row, fence = await _run_fence(session, issuer.run_id)
    _check_scope(row, fence, issuer)
    if job is not None:
        group = _intent_groups(job["metadata"]).get(issuer.claim_key())
        if (
            not isinstance(group, dict)
            or group.get("owner_id") != issuer.job_owner_id
            or group.get("generation") != issuer.job_generation
            or outbox_id not in group.get("outbox_ids", [])
            or job["status"] == "cancelled"
        ):
            raise _lost("Saved claim has no outstanding authorized intent")
        if group.get("sealed") is True:
            if group.get("outcome") not in {"completed", "failed", "parked", "deferred"}:
                raise _lost("Saved claim has no normal producer seal")
        elif group.get("sealed") is not False or not _claim_matches(job, issuer):
            raise _lost("Unsealed producer no longer owns its claim")
    elif not fence["sealed"] and not (row["status"] == "cancelled" and _is_cancelled_terminal_intent(issuer)):
        if live_failure is not None:
            recoverable_join = await session.scalar(
                sa.text("""
                SELECT EXISTS (
                    SELECT 1 FROM foreground_continuations checkpoint
                    JOIN batch_jobs job ON job.id=checkpoint.job_id
                    WHERE checkpoint.run_id=:run_id AND checkpoint.phase='joined'
                      AND checkpoint.issuer=CAST(:issuer AS jsonb)
                      AND job.status IN ('queued','processing')
                      AND job.operation='foreground_continuation'
                      AND NOT EXISTS (
                        SELECT 1 FROM conversation_root_turn_leases newer
                        WHERE newer.conversation_id=:conversation_id AND newer.generation>:generation
                      )
                )
                """),
                {
                    "run_id": issuer.run_id,
                    "issuer": canonical_json_bytes(issuer.root_payload()).decode(),
                    "conversation_id": issuer.conversation_id,
                    "generation": issuer.generation,
                },
            )
            if not recoverable_join:
                raise live_failure
        if row["status"] not in {"queued", "running", "waiting_for_user"}:
            raise _lost("Root ended without its normal producer seal")
    elif row["status"] not in {"completed", "failed"} and not (
        row["status"] == "cancelled" and _is_cancelled_terminal_intent(issuer)
    ):
        # Parking permits only intents admitted by the old producer before its
        # seal. The successor cannot install its issuer until these rows drain.
        parked = row["status"] == "waiting_for_user" and await session.scalar(
            sa.text("""
            SELECT EXISTS (
                SELECT 1 FROM foreground_approval_checkpoints checkpoint
                JOIN approval_dispatch_waits wait ON wait.job_id=checkpoint.job_id
                JOIN batch_jobs job ON job.id=checkpoint.job_id
                WHERE checkpoint.run_id=:run_id AND checkpoint.parked_at IS NOT NULL
                  AND checkpoint.started_at IS NULL AND wait.protocol='foreground_v1'
                  AND job.status IN ('queued','processing')
                  AND checkpoint.original_writer || jsonb_build_object('sealed', true)=CAST(:fence AS jsonb)
            )
            """),
            {"run_id": issuer.run_id, "fence": canonical_json_bytes(fence).decode()},
        )
        if not parked:
            raise _lost("Root seal does not belong to a terminal outcome or recorded approval handoff")
    if issuer.job_id is not None:
        await _require_claim_target(session, issuer)
    resolved = await _target_hint(session, target)  # hint only: do not lock the entity before C locks its row
    if canonical_json_bytes(resolved.model_dump(mode="json")) != canonical_json_bytes(
        issuer.target.model_dump(mode="json")
    ):
        raise _lost("Saved intent no longer identifies its admitted target")
    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    token = _replayed_writer.set((session, transaction, issuer))
    try:
        yield
    finally:
        _replayed_writer.reset(token)


async def fence_generated_writer_in_session(
    session: Any,
    conversation_id: str,
    *,
    root_call_id: str | None = None,
    call_id: str | None = None,
    part_id: str | None = None,
    parent_call_id: str | None = None,
    required: bool = False,
) -> bool:
    """Fence generated persistence; independent authorized input/system mutations are not issuers."""

    replay = _replayed_writer.get()
    if replay is not None:
        replay_session, replay_transaction, issuer = replay
        transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
        descendant = transaction
        while descendant is not None and descendant is not replay_transaction:
            descendant = descendant.parent
        if (
            replay_session is not session
            or not replay_transaction.is_active
            or descendant is not replay_transaction
            or issuer.conversation_id != conversation_id
        ):
            raise _lost("A replay guard cannot authorize another transaction")
        target = issuer.target
        expected_ids = target.expected_part_ids()
        if (
            (root_call_id is not None and root_call_id != issuer.response_root_call_id)
            or (part_id is not None and part_id not in expected_ids)
            or (call_id is not None and call_id != target.call_id)
        ):
            raise _lost("A replay guard cannot authorize another target")
        return True
    lease, claim = current_root_turn(), job_claim.current_job_claim()
    if lease is None and claim is not None:
        job = await lock_job_claim_row(session, claim.job_id)
        metadata = job["metadata"]
        if isinstance(metadata, dict) and is_internal_wake_operation(metadata.get("operation")):
            _require_scheduling_claim(job, claim, conversation_id)
            if required:
                raise _lost("A scheduling claim cannot issue generated output without its actual root owner")
            # The caller still owns authorization of independent input/system mutations.
            return False
    if lease is None and claim is None:
        if required:
            raise _lost("Generated conversation persistence has no actual writer")
        return False
    # Capture retains the same scope locks; no new public permission is installed.
    await capture_current_writer_in_session(
        session,
        WriterIntentTarget(
            kind="scope",
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            call_id=call_id or (_response_root.get() or (turn.root_call_id if (turn := current_root_turn()) else None)),
            part_id=part_id,
            parent_call_id=parent_call_id,
        ),
    )
    return True


async def register_response_roots_in_session(
    session: Any, run_id: str, roots: list[str], *, cancellation_handles: dict[str, str]
) -> None:
    """Only the actual server-created compare slots extend the bounded response set."""
    lease = current_root_turn()
    if lease is None or lease.run_id != run_id:
        raise _lost("Response slots require their actual admitted root owner")
    lease.check()
    await fence_root_turn_transaction(session, lease.authority)
    for value in roots:
        _identity(value)
    row, fence = await _run_fence(session, run_id, exclusive=True)
    if fence["sealed"] or fence["revoked_response_root_call_ids"] or row["status"] not in {"queued", "running"}:
        raise _lost("A closed response cannot add variants")
    merged = list(dict.fromkeys([*fence["response_root_call_ids"], *roots]))
    if len(merged) > 4:
        raise ValueError("Compare supports one primary response and at most three alternates")
    if (
        set(cancellation_handles) != set(merged)
        or len(set(cancellation_handles.values())) != len(merged)
        or fence["response_cancellation_handles"] != {row["root_call_id"]: row["root_call_id"]}
    ):
        raise _lost("Compare cancellation handles must be registered once at actual slot admission")
    for handle in cancellation_handles.values():
        _identity(handle)
    updated = {**fence, "response_root_call_ids": merged, "response_cancellation_handles": cancellation_handles}
    await session.execute(
        sa.text(
            "UPDATE conversation_runs SET extra_metadata=jsonb_set(extra_metadata, ARRAY[:key], CAST(:value AS jsonb))"
            " WHERE id=:id"
        ),
        {"id": run_id, "key": RUN_WRITER_KEY, "value": canonical_json_bytes(updated).decode()},
    )


async def seal_root_writer_in_session(
    session: Any, run_id: str, *, outcome: str, error_info: dict[str, object] | None = None
) -> tuple[str, dict[str, object] | None]:

    lease = current_root_turn()
    if lease is None or lease.run_id != run_id:
        return outcome, error_info  # detached/orphan finalization never fabricates a seal
    lease.check()
    await fence_root_turn_transaction(session, lease.authority)
    row, fence = await _run_fence(session, run_id, exclusive=True)
    if row["status"] not in {"queued", "running", "waiting_for_user"}:
        return outcome, error_info
    if (
        row["conversation_id"] != lease.authority.conversation_id
        or row["root_turn_generation"] != lease.authority.generation
        or fence["issuer"].get("tenant_name") != lease.authority.tenant_name
        or fence["issuer"].get("actor_id") != row["user_id"]
        or fence["issuer"].get("owner_id") != str(lease.authority.owner_id)
        or fence["issuer"].get("generation") != lease.authority.generation
        or fence["issuer"].get("attempt_id") != lease.authority.attempt_id
    ):
        raise _lost("A different owner cannot seal this producer")
    if lease.response_root_call_ids and outcome == "completed" and lease.response_stream_finished:
        if tuple(fence["response_root_call_ids"]) != lease.response_root_call_ids:
            raise _lost("Compare outcome does not belong to this admitted response set")
        remaining = [
            root for root in fence["response_root_call_ids"] if root not in fence["revoked_response_root_call_ids"]
        ]
        if not remaining:
            outcome, error_info = "cancelled", None
        else:
            if fence["revoked_response_root_call_ids"] and len(remaining) != 1:
                raise _lost("Compare selection has no unique remaining response")
            selected = remaining[0] if len(remaining) == 1 else row["root_call_id"]
            actual = lease.response_outcomes.get(selected)
            if actual is None:
                outcome, error_info = (
                    "failed",
                    {
                        "error_type": "IncompleteCompareResponse",
                        "error_message": "The selected response ended without a terminal outcome.",
                        "terminal_outcome": "incomplete",
                        "root_call_id": selected,
                    },
                )
            else:
                outcome, error_info = actual
    if outcome not in {"completed", "failed"}:
        return outcome, error_info
    await session.execute(
        sa.text(
            "UPDATE conversation_runs SET extra_metadata=jsonb_set(extra_metadata, ARRAY[:key,'sealed'], 'true'::jsonb)"
            " WHERE id=:id"
        ),
        {"id": run_id, "key": RUN_WRITER_KEY},
    )

    return outcome, error_info


@dataclass(frozen=True)
class SelectedResponseWriter:
    run_id: str
    actor_id: str
    agent_id: str
    started_at: datetime
    root_call_id: str
    response_root_call_ids: tuple[str, ...]
    cancellation_handles: tuple[tuple[str, str], ...]


async def select_response_writer_in_session(
    session: Any, conversation_id: str, kept_root_call_id: str
) -> SelectedResponseWriter | None:
    """Revoke actual registered siblings while retaining the selected producer's identity."""
    await session.execute(
        sa.text("SELECT conversation_id FROM conversation_root_turn_leases WHERE conversation_id=:id FOR SHARE"),
        {"id": conversation_id},
    )
    candidates = (
        (
            await session.execute(
                sa.text("""
                    SELECT id, status, started_at, extra_metadata
                    FROM conversation_runs
                    WHERE conversation_id=:conversation_id AND
                        (root_call_id=:base OR extra_metadata->:key->'response_root_call_ids' ? :kept)
                    ORDER BY id LIMIT 2 FOR UPDATE
                """),
                {
                    "conversation_id": conversation_id,
                    "base": compare_variant_group(kept_root_call_id),
                    "key": RUN_WRITER_KEY,
                    "kept": kept_root_call_id,
                },
            )
        )
        .mappings()
        .all()
    )
    if not candidates:
        return None
    if len(candidates) != 1:
        raise _lost("Compare response has more than one admitted owner")
    candidate = candidates[0]
    if isinstance(candidate["extra_metadata"], dict) and RUN_WRITER_KEY not in candidate["extra_metadata"]:
        if candidate["status"] in {"completed", "failed", "cancelled"}:
            return None  # historical selection cannot manufacture a writer or cancellation handle
        raise _lost("Active compare response lacks its admitted writer")
    row, fence = await _run_fence(session, candidate["id"], exclusive=True)
    issuer = WriterIssuer(
        **{**fence["issuer"], "owner_id": UUID(fence["issuer"]["owner_id"])},
        response_root_call_id=kept_root_call_id,
        target=WriterIntentTarget(kind="scope", conversation_id=conversation_id, root_call_id=kept_root_call_id),
    )
    issuer.require_identity()
    _check_scope(row, fence, issuer)
    roots = tuple(fence["response_root_call_ids"])
    if len(roots) < 2 and row["status"] in {"queued", "running", "waiting_for_user"}:
        raise _lost("Compare response slots have not been admitted")
    if kept_root_call_id not in roots or kept_root_call_id in fence["revoked_response_root_call_ids"]:
        raise _lost("Selected compare response is not an active admitted scope")
    agent_id = candidate["extra_metadata"].get("agent_id")
    _identity(agent_id)
    discarded = [root for root in roots if root != kept_root_call_id]
    if any(fence["response_cancellation_handles"][root] == row["root_call_id"] for root in discarded):
        raise _lost("Discarded compare response cannot cancel the shared turn handle")
    await revoke_response_writers_in_session(session, conversation_id, root_call_ids=discarded)
    return SelectedResponseWriter(
        run_id=row["id"],
        actor_id=row["user_id"],
        agent_id=agent_id,
        started_at=candidate["started_at"],
        root_call_id=row["root_call_id"],
        response_root_call_ids=roots,
        cancellation_handles=tuple((root, fence["response_cancellation_handles"][root]) for root in discarded),
    )


async def revoke_response_writers_in_session(
    session: Any,
    conversation_id: str,
    *,
    root_call_ids: list[str] | None = None,
    run_ids: list[str] | None = None,
) -> None:
    """The authorized cancellation/replacement owner calls this before locking conversation/entities."""
    if root_call_ids is None and run_ids is None:
        raise ValueError("Revocation requires exact actual run or response identities")
    await session.execute(
        sa.text("SELECT conversation_id FROM conversation_root_turn_leases WHERE conversation_id=:id FOR SHARE"),
        {"id": conversation_id},
    )
    rows = (
        (
            await session.execute(
                sa.text("""
        SELECT id, extra_metadata FROM conversation_runs
        WHERE conversation_id=:conversation_id AND
          (id=ANY(CAST(:run_ids AS text[])) OR
           extra_metadata->:key->'response_root_call_ids' ?| CAST(:roots AS text[]))
        ORDER BY id FOR UPDATE
    """),
                {
                    "conversation_id": conversation_id,
                    "run_ids": run_ids or [],
                    "roots": root_call_ids or [],
                    "key": RUN_WRITER_KEY,
                },
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        fence = row["extra_metadata"].get(RUN_WRITER_KEY)
        if fence is None:
            continue  # legacy row is not retrospectively granted writer authority
        if not isinstance(fence, dict) or not isinstance(fence.get("response_root_call_ids"), list):
            raise _lost("Stored writer scopes are malformed")
        selected = (
            fence["response_root_call_ids"]
            if row["id"] in (run_ids or [])
            else [value for value in fence["response_root_call_ids"] if value in (root_call_ids or [])]
        )
        revoked = list(dict.fromkeys([*fence["revoked_response_root_call_ids"], *selected]))
        await session.execute(
            sa.text(
                "UPDATE conversation_runs SET extra_metadata=jsonb_set(extra_metadata,"
                " ARRAY[:key,'revoked_response_root_call_ids'], CAST(:value AS jsonb))"
                " WHERE id=:id"
            ),
            {"id": row["id"], "key": RUN_WRITER_KEY, "value": canonical_json_bytes(revoked).decode()},
        )


async def revoke_run_writers_in_session(session: Any, run_pairs: Sequence[tuple[str, str]]) -> None:
    """Revoke at most one owned admission page without per-admission database calls.

    The authenticated admission owner supplies exact saved (conversation, run)
    pairs, never independent ID sets. Locks remain held for its Stop transaction.
    """
    if len(run_pairs) > 100:
        raise ValueError("Writer revocation supports at most 100 actual admission pairs")
    if not run_pairs:
        return
    pairs: list[tuple[str, str]] = []
    for pair in run_pairs:
        if type(pair) is not tuple or len(pair) != 2:
            raise ValueError("Writer revocation requires exact conversation/run pairs")
        pairs.append((_identity(pair[0]), _identity(pair[1])))
    if len(set(pairs)) != len(pairs) or len({run_id for _, run_id in pairs}) != len(pairs):
        raise ValueError("Writer revocation cannot repeat an actual run")
    parameters = {
        "pairs": canonical_json_bytes(
            [{"conversation_id": conversation_id, "run_id": run_id} for conversation_id, run_id in sorted(pairs)]
        ).decode(),
        "key": RUN_WRITER_KEY,
    }
    locked_conversations = set(
        (
            await session.execute(
                sa.text("""
        SELECT l.conversation_id FROM conversation_root_turn_leases l
        JOIN (
            SELECT DISTINCT p.conversation_id
            FROM jsonb_to_recordset(CAST(:pairs AS jsonb)) AS p(conversation_id text, run_id text)
        ) wanted ON wanted.conversation_id=l.conversation_id
        ORDER BY l.conversation_id FOR SHARE OF l
    """),
                parameters,
            )
        ).scalars()
    )
    rows = (
        (
            await session.execute(
                sa.text("""
        SELECT r.id, r.conversation_id, r.root_call_id, r.root_turn_generation,
               r.user_id, r.status, r.extra_metadata
        FROM conversation_runs r
        JOIN jsonb_to_recordset(CAST(:pairs AS jsonb)) AS p(conversation_id text, run_id text)
          ON r.conversation_id=p.conversation_id AND r.id=p.run_id
        ORDER BY r.conversation_id, r.id FOR UPDATE OF r
    """),
                parameters,
            )
        )
        .mappings()
        .all()
    )
    if {(row["conversation_id"], row["id"]) for row in rows} != set(pairs):
        raise _lost("A saved admission no longer identifies its exact conversation/run pair")
    updates = []
    for row in rows:
        if not isinstance(row["extra_metadata"], dict):
            raise _lost("Stored run metadata is malformed")
        if row["extra_metadata"].get(RUN_WRITER_KEY) is None:
            continue  # legacy rows receive no retrospective issuer or response grant
        _, fence = _parsed_run_fence(row)
        if (
            row["conversation_id"] not in locked_conversations
            or row["root_call_id"] not in fence["response_root_call_ids"]
        ):
            raise _lost("An admitted writer is missing its canonical lease or primary response record")
        issuer = WriterIssuer(
            **{**fence["issuer"], "owner_id": UUID(fence["issuer"]["owner_id"])},
            response_root_call_id=row["root_call_id"],
            target=WriterIntentTarget(kind="scope", conversation_id=row["conversation_id"]),
        )
        issuer.require_identity()
        if (
            issuer.tenant_name != resolved_tenant_name()
            or issuer.run_id != row["id"]
            or issuer.conversation_id != row["conversation_id"]
            or issuer.actor_id != row["user_id"]
            or issuer.generation != row["root_turn_generation"]
            or canonical_json_bytes(fence["issuer"]) != canonical_json_bytes(issuer.root_payload())
        ):
            raise _lost("Saved admission writer belongs to another run or canonical tenant")
        updates.append(
            {
                "conversation_id": row["conversation_id"],
                "run_id": row["id"],
                "revoked": fence["response_root_call_ids"],
            }
        )
    if not updates:
        return
    changed = (
        await session.execute(
            sa.text("""
        UPDATE conversation_runs r
        SET extra_metadata=jsonb_set(r.extra_metadata, ARRAY[:key,'revoked_response_root_call_ids'], p.revoked)
        FROM jsonb_to_recordset(CAST(:updates AS jsonb))
             AS p(conversation_id text, run_id text, revoked jsonb)
        WHERE r.conversation_id=p.conversation_id AND r.id=p.run_id
        RETURNING r.conversation_id, r.id
    """),
            {"key": RUN_WRITER_KEY, "updates": canonical_json_bytes(updates).decode()},
        )
    ).all()
    if {(row.conversation_id, row.id) for row in changed} != {
        (item["conversation_id"], item["run_id"]) for item in updates
    }:
        raise _lost("Locked writer revocation did not retain its exact admission targets")


async def _require_claim_target(session: Any, issuer: WriterIssuer) -> None:
    lineage_call = issuer.target.call_id
    if issuer.target.kind == "scope" and issuer.target.parent_call_id is not None:
        existing = await session.scalar(
            sa.text(
                "SELECT id FROM conversation_parts"
                " WHERE conversation_id=:conversation_id AND call_id=:call_id"
                " AND part_type IN ('tool_request','sub_agent_request') LIMIT 1"
            ),
            {"conversation_id": issuer.conversation_id, "call_id": lineage_call},
        )
        if existing is None:
            lineage_call = issuer.target.parent_call_id
    found = await session.scalar(
        sa.text("""
        WITH RECURSIVE parents AS (
            SELECT call_id, parent_call_id, ARRAY[call_id]::text[] AS visited
            FROM conversation_parts
            WHERE conversation_id=:conversation_id AND call_id=:call_id
              AND part_type IN ('tool_request','sub_agent_request') AND replaced_at IS NULL
            UNION ALL
            SELECT request.call_id, request.parent_call_id, parents.visited || request.call_id
            FROM conversation_parts request JOIN parents ON request.call_id=parents.parent_call_id
            WHERE request.conversation_id=:conversation_id
              AND request.part_type IN ('tool_request','sub_agent_request') AND request.replaced_at IS NULL
              AND NOT request.call_id=ANY(parents.visited)
        )
        SELECT EXISTS(SELECT 1 FROM parents WHERE call_id=:request_call_id)
    """),
        {
            "conversation_id": issuer.conversation_id,
            "call_id": lineage_call,
            "request_call_id": issuer.job_request_call_id,
        },
    )
    if found is not True:
        raise _lost("Claimed producer cannot write a sibling execution's result")


async def fence_part_writer_in_session(session: Any, part: Any) -> None:
    """The persistence owner supplies the actual typed part, not an HTTP/model authority hint."""
    generated = part.part_type in {
        "agent_text",
        "agent_reasoning",
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
    }
    replay = _replayed_writer.get()
    if part.part_type == "user" and replay is None:
        lease = current_root_turn()
        if lease is not None:
            response_root = _response_root.get() or lease.root_call_id
            if part.root_call_id != response_root:
                if (
                    lease.run_id is None
                    or lease.root_call_id is None
                    or part.conversation_id != lease.authority.conversation_id
                    or part.parent_call_id is not None
                    or part.replaced_at is not None
                ):
                    raise _lost("Human input does not belong to the admitted root")
                # Retry keeps the original input's lineage; its new run owns that
                # message without granting the failed response's generated scope.
                issuer = await capture_current_writer_in_session(
                    session,
                    WriterIntentTarget(
                        kind="scope",
                        conversation_id=part.conversation_id,
                        root_call_id=response_root,
                        call_id=response_root,
                    ),
                )
                if issuer.job_id is not None:
                    raise _lost("A claimed child cannot enrich another root's human input")
                message_id = await session.scalar(
                    sa.text(
                        "SELECT message_id FROM conversation_runs WHERE id=:run_id AND conversation_id=:conversation_id"
                    ),
                    {"run_id": issuer.run_id, "conversation_id": issuer.conversation_id},
                )
                if message_id != part.id:
                    raise _lost("Human input is not the current run's admitted message")
                return
    if replay is not None:
        _, _, issuer = replay
        target = issuer.target
        if target.kind == "snapshot":
            raise _lost("Request-snapshot replay cannot mutate conversation parts")
        if target.kind == "execution_part":
            expected_ids = target.expected_part_ids()
            if part.id not in expected_ids or part.call_id != target.call_id:
                raise _lost("Completion replay cannot mutate another execution")
        elif target.kind in {"text", "reasoning"}:
            if _is_cancelled_terminal_intent(issuer) and (
                part.status != "cancelled"
                or part.parent_call_id is not None
                or part.root_call_id != issuer.response_root_call_id
                or part.content != ""
                or not isinstance(part.extra_metadata, dict)
                or part.extra_metadata.get("cancelled") is not True
            ):
                raise _lost("Cancellation terminal intent cannot write ordinary output")
            expected_type = "agent_text" if target.kind == "text" else "agent_reasoning"
            if part.id != target.part_id or part.part_type != expected_type or part.call_id != target.call_id:
                raise _lost("Transcript replay cannot mutate another part")
        else:
            raise _lost("Saved intent does not own this conversation part")
    await fence_generated_writer_in_session(
        session,
        part.conversation_id,
        root_call_id=part.root_call_id,
        call_id=part.call_id,
        part_id=part.id,
        parent_call_id=part.parent_call_id,
        required=generated,
    )


def require_non_replay_writer() -> None:
    """Saved transcript/snapshot intents cannot authorize unrelated artifact/checkpoint writes."""
    if _replayed_writer.get() is not None:
        raise _lost("Historical intent does not authorize this persistence sink")


async def fence_run_admission_in_session(session: Any, conversation_id: str) -> None:
    """Lifecycle admission precedes response ownership; retain genuine current producer locks if present."""

    claim = job_claim.current_job_claim()
    if claim is not None:
        await fence_active_job_claim_in_session(session, claim)
    lease = current_root_turn()
    if lease is not None and lease.authority.conversation_id == conversation_id:
        lease.check()
        await fence_root_turn_transaction(session, lease.authority)


async def fence_run_owner_in_session(session: Any, run_id: str) -> None:
    """The whole-turn owner may finalize a selected winner even when its primary response was discarded."""

    require_non_replay_writer()
    lease = current_root_turn()
    claim = job_claim.current_job_claim()
    if lease is None:
        if claim is not None and claim.operation == "foreground_approval":
            await fence_active_job_claim_in_session(session, claim)
            valid = await session.scalar(
                sa.text("""
                SELECT EXISTS (SELECT 1 FROM foreground_approval_checkpoints
                    WHERE job_id=:job_id AND run_id=:run_id)
            """),
                {"job_id": claim.job_id, "run_id": run_id},
            )
            if not valid:
                raise _lost("An approval worker cannot settle another run")
            if await session.scalar(sa.exists(foreground_successor_query(claim.job_id, run_id)).select()):
                raise _lost("An approval predecessor cannot settle its handed-off run")
        return  # existing detached/orphan lifecycle recovery cannot seal a producer
    if lease.run_id != run_id:
        raise _lost("A turn cannot finalize another run")
    if claim is not None:
        await fence_active_job_claim_in_session(session, claim)
    lease.check()
    await _lock_live_root(session, lease.authority)
    row, fence = await _run_fence(session, run_id, exclusive=True)
    if (
        row["conversation_id"] != lease.authority.conversation_id
        or row["root_turn_generation"] != lease.authority.generation
        or fence["issuer"].get("tenant_name") != lease.authority.tenant_name
        or fence["issuer"].get("actor_id") != row["user_id"]
        or fence["issuer"].get("owner_id") != str(lease.authority.owner_id)
        or fence["issuer"].get("generation") != lease.authority.generation
        or fence["issuer"].get("attempt_id") != lease.authority.attempt_id
    ):
        raise _lost("Only the actual turn owner can settle its run")


async def fence_current_root_turn(session: AsyncSession, conversation_id: str) -> None:
    """Fence the caller's transaction before a protected write to ``conversation_id``.

    Repeated fences in one transaction share its row lock and validation.
    Writers outside a bound turn (input admission, outbox, background children)
    and writes to other conversations are independent and not fenced.
    """
    if await fence_generated_writer_in_session(session, conversation_id):
        return
    lease = current_root_turn()
    if lease is None or conversation_id != lease.authority.conversation_id:
        return
    lease.check()
    authority = lease.authority
    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    if transaction is not None and session.info.get("root_turn_fence") == (transaction, authority):
        return
    try:
        await fence_root_turn_transaction(session, authority)
    except (RootTurnAuthorityLost, RootTurnAuthorityUnavailable) as exc:
        lease.revoke(exc)
        raise
    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    session.info["root_turn_fence"] = (transaction, authority)
