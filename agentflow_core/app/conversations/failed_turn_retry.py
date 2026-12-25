"""Admit a deliberate retry of the caller's latest failed root chat turn.

A retry keeps the turn's identity: the conversation, the client ``message_id``
and the persisted user message are reused, and the failed run stays failed (a
terminal run is immutable). One transaction, serialized on the conversation row,
validates the failed turn against the snapshot accepted with it, retires the
failed attempt's partial assistant output, reserves fresh sequence space and
creates the run that answers the message. The run then takes the root-turn
lease like any other chat turn.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from agentflow_core import conversation_part_store
from agentflow_core.chat_runs.agent_chat_runtime import ACCEPTED_REQUEST_METADATA_KEY, start_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database import conversation_part_queries, conversation_run_store
from agentflow_core.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    SYSTEM_EVENT_PART_TYPE,
    ConversationPartData,
    ConversationRunData,
    PromptBlockDefinition,
)
from agentflow_core.database.child_notice_receipts import CHILD_NOTICE_RECEIPT_KEY
from agentflow_core.database.connection import get_database, tenant_session_scope, tenant_write_scope
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import ConversationPart, ConversationRun, PromptBlock, PromptConfig
from agentflow_core.database.response_write_fences import revoke_response_writers_in_session
from agentflow_core.models.system_events import SystemEventTriggerType
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.catalog import build_agent_prompt_block_catalog, default_prompt_block_ids
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject

_REQUEST_PART_TYPES = ("tool_request", "sub_agent_request")
_RESPONSE_PART_TYPES = ("tool_response", "sub_agent_response")
_PARTIAL_ROOT_OUTPUT_PART_TYPES = (AGENT_TEXT_PART_TYPE, AGENT_REASONING_PART_TYPE)


class FailedTurnRetryRefused(Exception):
    """The turn cannot be retried as requested. ``reason`` is the wire code."""

    def __init__(self, reason: str, *, run_id: str | None = None, root_call_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.run_id = run_id
        self.root_call_id = root_call_id


class FailedTurnRetryInFlight(FailedTurnRetryRefused):
    """Another run on the conversation is still in flight."""

    def __init__(self, *, run_id: str, root_call_id: str | None) -> None:
        super().__init__("turn_in_flight", run_id=run_id, root_call_id=root_call_id)


class FailedTurnRetryInputChanged(FailedTurnRetryRefused):
    """The retry's execution fields differ from the snapshot accepted with the failed turn."""

    def __init__(self, *, run_id: str, root_call_id: str | None, fields: list[str]) -> None:
        super().__init__("accepted_input_changed", run_id=run_id, root_call_id=root_call_id)
        self.fields = fields


@dataclass(frozen=True, slots=True)
class FailedTurnRetryAdmission:
    run_id: str
    retry_of_run_id: str
    user_seq: int | None
    user_started_at: datetime | None
    initial_seq: int | None


@dataclass(frozen=True, slots=True)
class AcceptedChatTurnTarget:
    agent_id: str
    run_id: str
    root_call_id: str | None
    request: dict[str, Any]
    request_fields_set: tuple[str, ...]


async def load_failed_turn_retry_target(
    *, conversation_id: str, message_id: str, user_id: str, session: AsyncSession | None = None
) -> AcceptedChatTurnTarget:
    """Read the owned accepted input; start/admission rechecks races before execution."""
    async with tenant_session_scope(session) as read_session:
        failed = await _latest_run_for_message(read_session, conversation_id, message_id)
    reference = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    if failed.user_id != user_id:
        raise FailedTurnRetryRefused("not_callers_turn", **reference)
    if failed.status in CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES:
        raise FailedTurnRetryInFlight(**reference)
    if failed.status != "failed":
        raise FailedTurnRetryRefused("turn_not_failed", **reference)
    return _accepted_chat_turn_target(failed, user_id=user_id)


async def load_accepted_chat_turn_target(
    *, conversation_id: str, message_id: str, user_id: str, session: AsyncSession | None = None
) -> AcceptedChatTurnTarget:
    """Load exact accepted input for deliberate replacement, independently of terminal outcome.

    Regeneration settles active work through normal turn admission; this read
    grants no cancellation or writer authority.
    """
    async with tenant_session_scope(session) as read_session:
        run = await _latest_run_for_message(read_session, conversation_id, message_id)
    return _accepted_chat_turn_target(run, user_id=user_id)


def _accepted_chat_turn_target(failed: ConversationRunData, *, user_id: str) -> AcceptedChatTurnTarget:
    reference = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    if failed.user_id != user_id:
        raise FailedTurnRetryRefused("not_callers_turn", **reference)
    agent_id = failed.metadata.get("agent_id")
    snapshot = failed.metadata.get(ACCEPTED_REQUEST_METADATA_KEY)
    if not isinstance(agent_id, str) or not agent_id or not isinstance(snapshot, dict):
        raise FailedTurnRetryRefused("accepted_input_unavailable", **reference)
    request = snapshot.get("request")
    if not isinstance(request, dict) or snapshot.get("principal_id") != user_id:
        raise FailedTurnRetryRefused("accepted_input_unavailable", **reference)
    _require_accepted_identity(failed, user_id, snapshot, agent_id=agent_id)
    if "request_fields_set" not in snapshot:
        raise FailedTurnRetryRefused("accepted_field_set_unavailable", **reference)
    fields = snapshot["request_fields_set"]
    if (
        not isinstance(fields, list)
        or any(type(field) is not str or field not in request for field in fields)
        or len(set(fields)) != len(fields)
        or "message" not in fields
    ):
        raise FailedTurnRetryRefused("accepted_input_unavailable", **reference)
    return AcceptedChatTurnTarget(agent_id, failed.id, failed.root_call_id, request, tuple(fields))


def changed_accepted_fields(accepted: JsonObject, requested: JsonObject) -> list[str]:
    """Top-level request fields whose values differ between the two snapshots."""
    # Server configuration is audited, but a deliberate retry uses today's authorized configuration.
    receipt_fields = {
        "accepted_at",
        "user_started_at",
        "prior_user_seq",
        "request_fields_set",
        "configuration_fingerprint",
        "prompt_fingerprint",
        "prompt_agents",
    }
    fields = {
        key
        for key in (accepted.keys() | requested.keys()) - receipt_fields - {"request"}
        if accepted.get(key) != requested.get(key)
    }
    old_input, new_input = accepted["request"], requested["request"]
    fields.update(key for key in old_input.keys() | new_input.keys() if old_input.get(key) != new_input.get(key))
    return sorted(fields)


async def with_prompt_fingerprint(session: AsyncSession, accepted: JsonObject) -> JsonObject:
    """One tenant query, then the canonical catalog's ownership/selection projection.

    Prompt bodies are transient inputs to the existing catalog validator, never part of the stored receipt.
    All delegated catalogs reuse these rows; no per-agent reads or matching-name authority policy.
    """
    agents = accepted["prompt_agents"]
    override = aliased(PromptConfig)
    configs = sa.select(
        sa.literal("config"),
        sa.func.jsonb_build_object(
            "id",
            sa.cast(PromptConfig.id, sa.String),
            "agent_id",
            PromptConfig.agent_id,
            "block_ids",
            PromptConfig.block_ids,
            "revision",
            PromptConfig.revision,
        ),
    ).where(
        PromptConfig.agent_id.in_(agents),
        sa.or_(
            PromptConfig.user_id == accepted["principal_id"],
            sa.and_(
                PromptConfig.user_id.is_(None),
                ~sa.exists().where(
                    override.agent_id == PromptConfig.agent_id,
                    override.user_id == accepted["principal_id"],
                ),
            ),
        ),
    )
    metadata_columns = {
        "name": PromptBlock.name,
        "description": PromptBlock.description,
        "message": PromptBlock.message,
        "type": PromptBlock.block_type,
        "mode": PromptBlock.mode,
        "scope": PromptBlock.scope,
        "tags": PromptBlock.tags,
        "order": PromptBlock.order_index,
        "ttl": PromptBlock.ttl,
        "agents": PromptBlock.agents,
        "owner_agent_id": PromptBlock.owner_agent_id,
        "owner_scope": PromptBlock.owner_scope,
        "available": PromptBlock.available,
        "revision": PromptBlock.revision,
        "body": PromptBlock.body,
    }
    blocks = sa.select(
        sa.literal("block"),
        sa.func.jsonb_build_object(*(value for key, column in metadata_columns.items() for value in (key, column))),
    ).where(
        PromptBlock.live(),
        sa.or_(PromptBlock.owner_agent_id.in_(agents), PromptBlock.owner_agent_id.is_(None)),
    )
    rows = list(await session.execute(configs.union_all(blocks)))
    selected_configs = {payload["agent_id"]: payload for kind, payload in rows if kind == "config"}
    block_rows = [PromptBlockDefinition.model_validate(payload) for kind, payload in rows if kind == "block"]
    revisions = []
    for agent_id, agent in agents.items():
        catalog = build_agent_prompt_block_catalog(
            agent_name=agent["name"],
            owner_agent_id=agent_id,
            role=agent["role"],
            db_prompt_blocks=block_rows,
        )
        configuration = selected_configs.get(agent_id)
        if configuration is not None:
            revisions.append(("config", agent_id, configuration["id"], configuration["revision"]))
            selected = set(configuration["block_ids"])
        else:
            selected = set(default_prompt_block_ids(catalog, agent_name=agent["name"]))
            # Unconfigured runtime additions use this same canonical catalog, not saved opt-outs.
            selected.update(
                item.id
                for item in catalog
                if item.block_type == "dynamic" and prompt_block_registry.get_block(item.id) is None
            )
        for item in catalog:
            if (
                item.available
                and (item.id in selected or not item.capabilities.can_remove)
                and item.revision is not None
            ):
                revisions.append(("block", agent_id, item.owner_agent_id, item.id, item.revision))
    return {
        **accepted,
        "prompt_fingerprint": hashlib.sha256(
            json.dumps(sorted(revisions, key=lambda value: json.dumps(value)), separators=(",", ":")).encode()
        ).hexdigest(),
    }


async def accept_chat_turn(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str,
    agent_id: str,
    stream: bool,
    origin_type: str,
    client_call_id: str | None,
    run_id: str,
    accepted_request: JsonObject,
    user_started_at: datetime,
    session: AsyncSession | None = None,
) -> JsonObject:
    """Commit acceptance before attachment I/O/input insertion using the existing run row.

    A caller that passes ``session`` commits the acceptance and notifies the conversation stream after its commit.
    """
    async with tenant_write_scope(session) as write_session:
        await _lock_conversation(write_session, conversation_id)
        active = await write_session.scalar(
            sa.select(ConversationRun.id)
            .where(
                ConversationRun.conversation_id == conversation_id,
                ConversationRun.id != run_id,
                ConversationRun.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
            )
            .limit(1)
        )
        if active is not None:
            raise FailedTurnRetryInFlight(run_id=active, root_call_id=None)
        existing_turn = await write_session.scalar(
            sa.select(ConversationRun.id)
            .where(
                ConversationRun.conversation_id == conversation_id,
                ConversationRun.message_id == message_id,
            )
            .limit(1)
        )
        if existing_turn is not None:
            raise FailedTurnRetryRefused("accepted_turn_exists", run_id=existing_turn)
        prior_user_seq = await write_session.scalar(
            sa.select(sa.func.max(ConversationPart.seq)).where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.part_type == "user",
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.extra_metadata[CHILD_NOTICE_RECEIPT_KEY].as_boolean().is_distinct_from(True),
                ConversationPart.replaced_at.is_(None),
            )
        )
        receipt = {
            **await with_prompt_fingerprint(write_session, accepted_request),
            "accepted_at": utc_now_aware().isoformat(),
            "user_started_at": user_started_at.isoformat(),
            "prior_user_seq": prior_user_seq,
        }
        await start_conversation_run(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=user_id,
            agent_id=agent_id,
            stream=stream,
            origin_type=origin_type,
            execution_kind="foreground",
            client_call_id=client_call_id,
            accepted_request=receipt,
            run_id=run_id,
            session=write_session,
        )
    if session is None:
        await notify_conversation_stream_changed(conversation_id)
    return receipt


async def admit_failed_turn_retry(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str,
    agent_id: str,
    stream: bool,
    origin_type: str,
    client_call_id: str | None,
    accepted_request: JsonObject,
    run_id: str,
) -> FailedTurnRetryAdmission:
    """Validate the failed turn and create the run that retries it, in one transaction.

    Raises ``FailedTurnRetryRefused`` (or a subclass) without writing anything
    when the turn is not the caller's latest failed root turn, its accepted
    input differs, or a tool it dispatched has no recorded outcome. After the
    commit it notifies the conversation stream and supersedes the artifacts of
    the retired partial output.
    """
    admission, retired = await _admit_failed_turn_retry_transaction(
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=root_call_id,
        user_id=user_id,
        agent_id=agent_id,
        stream=stream,
        origin_type=origin_type,
        client_call_id=client_call_id,
        accepted_request=accepted_request,
        run_id=run_id,
    )
    await notify_conversation_stream_changed(conversation_id)
    if retired:
        await ConversationService._supersede_replaced_part_artifacts(
            conversation_id, {part_id for part_id, _ in retired}, {call_id for _, call_id in retired if call_id}
        )
    return admission


async def _admit_failed_turn_retry_transaction(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str,
    agent_id: str,
    stream: bool,
    origin_type: str,
    client_call_id: str | None,
    accepted_request: JsonObject,
    run_id: str,
    session: AsyncSession | None = None,
) -> tuple[FailedTurnRetryAdmission, list[tuple[str, str | None]]]:
    """The admission transaction of :func:`admit_failed_turn_retry`, and the retired ``(part_id, call_id)`` pairs.

    A caller that passes ``session`` commits, then notifies the stream and supersedes the retired parts' artifacts.
    """
    db = await get_database()
    async with tenant_write_scope(session) as write_session:
        # Hint only: acquire exact old run scopes before the conversation lock.
        # Every refusal below rolls the tentative revocation back with admission.
        retired_attempts = sa.select(ConversationRun.id, ConversationRun.root_call_id).where(
            ConversationRun.conversation_id == conversation_id,
            ConversationRun.message_id == message_id,
            ConversationRun.status == "failed",
            ConversationRun.root_call_id.is_not(None),
        )
        scope_hint = frozenset((row.id, row.root_call_id) for row in await write_session.execute(retired_attempts))

        await revoke_response_writers_in_session(
            write_session,
            conversation_id,
            run_ids=sorted(run_id for run_id, _ in scope_hint),
        )
        conversation_metadata = await _lock_conversation(write_session, conversation_id)
        failed = await _latest_run_for_message(write_session, conversation_id, message_id)
        await _require_retryable(
            write_session, failed, conversation_id, message_id, user_id, accepted_request, agent_id=agent_id
        )
        actual_attempts = frozenset((row.id, row.root_call_id) for row in await write_session.execute(retired_attempts))
        if actual_attempts != scope_hint:
            # Never expand run locks after Conversation: another attempt must be
            # re-admitted through the same lease -> run -> conversation order.
            raise FailedTurnRetryRefused("turn_superseded", run_id=failed.id, root_call_id=failed.root_call_id)
        receipt = failed.metadata[ACCEPTED_REQUEST_METADATA_KEY]
        user_part = await _require_original_user_part(
            write_session, failed, conversation_id, message_id, accepted_request
        )
        retired = (
            []
            if user_part is None
            else await _retire_failed_attempt_parts(
                write_session,
                conversation_id,
                message_id,
                user_seq=int(user_part.seq),
                conversation_metadata=conversation_metadata,
            )
        )
        initial_seq = (
            None
            if user_part is None
            else await ConversationPartStore(db).reserve_conversation_part_seq_block(
                conversation_id, conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE, session=write_session
            )
        )
        run_id = await start_conversation_run(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=user_id,
            agent_id=agent_id,
            stream=stream,
            origin_type=origin_type,
            execution_kind="foreground",
            client_call_id=client_call_id,
            accepted_request=receipt,
            run_id=run_id,
            retry_of_run_id=failed.id,
            session=write_session,
        )
    admission = FailedTurnRetryAdmission(
        run_id=run_id,
        retry_of_run_id=failed.id,
        user_seq=int(user_part.seq) if user_part is not None else None,
        user_started_at=user_part.started_at
        if user_part is not None
        else datetime.fromisoformat(receipt["user_started_at"]),
        initial_seq=initial_seq,
    )
    return admission, retired


async def check_failed_turn_retry(
    *,
    conversation_id: str,
    message_id: str,
    user_id: str,
    agent_id: str,
    accepted_request: JsonObject,
    preflight_only: bool = False,
    session: AsyncSession | None = None,
) -> ConversationRunData:
    """Refuse a retry before its response is accepted, with the admission's own rules.

    Advisory and read-only: ``admit_failed_turn_retry`` re-validates under the
    conversation lock, so a concurrent change between the two is still refused.
    """
    async with tenant_session_scope(session) as read_session:
        failed = await _latest_run_for_message(read_session, conversation_id, message_id)
        if failed.status == "completed" or preflight_only:
            _require_accepted_identity(failed, user_id, accepted_request, agent_id=agent_id)
            if failed.status == "completed":
                raise FailedTurnRetryRefused("turn_not_failed", run_id=failed.id, root_call_id=failed.root_call_id)
            return failed
        await _require_retryable(
            read_session, failed, conversation_id, message_id, user_id, accepted_request, agent_id=agent_id
        )
        await _require_original_user_part(read_session, failed, conversation_id, message_id, accepted_request)
        return failed


async def _lock_conversation(session: AsyncSession, conversation_id: str) -> dict[str, Any]:
    """Serialize with other retries, regenerates and seq reservations on this conversation."""
    row = (
        await session.execute(
            sa.text("SELECT extra_metadata FROM conversations WHERE id = :conversation_id FOR UPDATE"),
            {"conversation_id": conversation_id},
        )
    ).first()
    if row is None:
        raise FailedTurnRetryRefused("accepted_turn_missing")
    if row.extra_metadata is None:
        return {}
    if not isinstance(row.extra_metadata, dict):
        raise ValueError(f"Conversation {conversation_id} metadata is not an object")
    return row.extra_metadata


async def _latest_run_for_message(session: AsyncSession, conversation_id: str, message_id: str) -> ConversationRunData:
    failed = await session.scalar(
        sa.select(ConversationRun)
        .where(ConversationRun.conversation_id == conversation_id, ConversationRun.message_id == message_id)
        .order_by(ConversationRun.started_at.desc(), ConversationRun.id.desc())
        .limit(1)
    )
    if failed is None:
        raise FailedTurnRetryRefused("accepted_turn_missing")
    return conversation_run_store.conversation_run_to_data(failed)


def _require_accepted_identity(
    failed: ConversationRunData, user_id: str, requested: dict[str, Any], *, agent_id: str
) -> None:
    run_ref = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    if failed.user_id != user_id:
        raise FailedTurnRetryRefused("not_callers_turn", **run_ref)
    if not agent_id or agent_id != failed.metadata.get("agent_id"):
        raise FailedTurnRetryInputChanged(fields=["agent_id"], **run_ref)
    snapshot = failed.metadata.get(ACCEPTED_REQUEST_METADATA_KEY)
    required = {
        "request",
        "configuration_fingerprint",
        "prompt_agents",
        "principal_id",
        "prompt_fingerprint",
        "accepted_at",
        "user_started_at",
        "prior_user_seq",
    }
    if not isinstance(snapshot, dict) or not required.issubset(snapshot):
        raise FailedTurnRetryRefused("accepted_input_unavailable", **run_ref)
    changed = changed_accepted_fields(snapshot, requested)
    if changed:
        raise FailedTurnRetryInputChanged(fields=changed, **run_ref)


async def _require_retryable(
    session: AsyncSession,
    failed: ConversationRunData,
    conversation_id: str,
    message_id: str,
    user_id: str,
    accepted_request: dict[str, Any],
    *,
    agent_id: str,
) -> None:
    run_ref = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    _require_accepted_identity(failed, user_id, accepted_request, agent_id=agent_id)
    in_flight = (
        await session.execute(
            sa.select(ConversationRun.id, ConversationRun.root_call_id)
            .where(
                ConversationRun.conversation_id == conversation_id,
                ConversationRun.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
            )
            .order_by(ConversationRun.started_at.desc())
            .limit(1)
        )
    ).first()
    if in_flight is not None:
        raise FailedTurnRetryInFlight(run_id=in_flight.id, root_call_id=in_flight.root_call_id)
    if failed.status != "failed":
        raise FailedTurnRetryRefused("turn_not_failed", **run_ref)
    later_run = await session.scalar(
        sa.select(ConversationRun.id)
        .where(
            ConversationRun.conversation_id == conversation_id,
            ConversationRun.id != failed.id,
            ConversationRun.started_at > failed.started_at,
        )
        .limit(1)
    )
    if later_run is not None:
        raise FailedTurnRetryRefused("turn_superseded", **run_ref)
    if await _has_uncertain_tool_action(session, conversation_id, message_id):
        raise FailedTurnRetryRefused("uncertain_tool_action", **run_ref)


async def _has_uncertain_tool_action(session: AsyncSession, conversation_id: str, message_id: str) -> bool:
    """An interrupted dispatch without durable proof that repeating the turn is safe.

    Only a tool's code-owned, captured no-effects declaration permits retry
    without its completed result. Historical requests and sub-agents retain
    the conservative refusal; a failed/cancelled write may still have effects.
    """
    request = aliased(ConversationPart)
    response = aliased(ConversationPart)
    attempt_roots = sa.select(ConversationRun.root_call_id).where(
        ConversationRun.conversation_id == conversation_id,
        ConversationRun.message_id == message_id,
        ConversationRun.root_call_id.is_not(None),
    )
    uncertain = await session.scalar(
        sa.select(request.id)
        .where(
            request.conversation_id == conversation_id,
            request.root_call_id.in_(attempt_roots),
            request.part_type.in_(_REQUEST_PART_TYPES),
            sa.or_(
                request.part_type != "tool_request",
                request.extra_metadata["tool_replay_policy"].astext.is_distinct_from("none"),
            ),
            request.replaced_at.is_(None),
            ~sa.exists().where(
                response.conversation_id == conversation_id,
                response.call_id == request.call_id,
                response.root_call_id == request.root_call_id,
                response.part_type.in_(_RESPONSE_PART_TYPES),
                response.status == "completed",
                response.replaced_at.is_(None),
            ),
        )
        .limit(1)
    )
    return uncertain is not None


async def _require_original_user_part(
    session: AsyncSession,
    failed: ConversationRunData,
    conversation_id: str,
    message_id: str,
    accepted_request: dict[str, Any],
) -> ConversationPartData | None:
    run_ref = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    user_part = await session.scalar(
        sa.select(ConversationPart).where(
            ConversationPart.id == message_id, ConversationPart.conversation_id == conversation_id
        )
    )
    if user_part is None:
        receipt = failed.metadata[ACCEPTED_REQUEST_METADATA_KEY]
        current_cursor = await session.scalar(
            sa.select(sa.func.max(ConversationPart.seq)).where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.part_type == "user",
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.extra_metadata[CHILD_NOTICE_RECEIPT_KEY].as_boolean().is_distinct_from(True),
                ConversationPart.replaced_at.is_(None),
            )
        )
        if current_cursor != receipt["prior_user_seq"]:
            raise FailedTurnRetryRefused("turn_superseded", **run_ref)
        return None
    part = conversation_part_queries.conversation_part_to_data(user_part)
    if (
        part.part_type != "user"
        or part.parent_call_id is not None
        or part.replaced_at is not None
        or part.content != accepted_request["request"]["message"]
        or part.started_at != datetime.fromisoformat(failed.metadata[ACCEPTED_REQUEST_METADATA_KEY]["user_started_at"])
    ):
        raise FailedTurnRetryRefused("accepted_user_part_unavailable", **run_ref)
    later_user = await session.scalar(
        sa.select(ConversationPart.id)
        .where(
            ConversationPart.conversation_id == conversation_id,
            ConversationPart.part_type == "user",
            ConversationPart.parent_call_id.is_(None),
            ConversationPart.extra_metadata[CHILD_NOTICE_RECEIPT_KEY].as_boolean().is_distinct_from(True),
            ConversationPart.replaced_at.is_(None),
            ConversationPart.seq > part.seq,
        )
        .limit(1)
    )
    if later_user is not None:
        raise FailedTurnRetryRefused("turn_superseded", **run_ref)
    return part


async def _retire_failed_attempt_parts(
    session: AsyncSession,
    conversation_id: str,
    message_id: str,
    *,
    user_seq: int,
    conversation_metadata: dict[str, Any],
) -> list[tuple[str, str | None]]:
    """Replace partial root output and unanswered replay-safe reads, retaining their audit rows.

    Completed tool request/result pairs are durable outcomes the retry must see
    (repeating them could repeat their effects). Any memory checkpoint covering
    the turn points at the retired output, so it is cleared in the same
    transaction.
    """
    now = utc_now_aware()
    attempt_roots = sa.select(ConversationRun.root_call_id).where(
        ConversationRun.conversation_id == conversation_id,
        ConversationRun.message_id == message_id,
        ConversationRun.status == "failed",
        ConversationRun.root_call_id.is_not(None),
    )
    response = aliased(ConversationPart)
    unanswered_read = sa.and_(
        ConversationPart.part_type == "tool_request",
        ConversationPart.extra_metadata["tool_replay_policy"].astext == "none",
        ~sa.exists().where(
            response.conversation_id == ConversationPart.conversation_id,
            response.root_call_id == ConversationPart.root_call_id,
            response.call_id == ConversationPart.call_id,
            response.part_type.in_(_RESPONSE_PART_TYPES),
            response.replaced_at.is_(None),
        ),
    )
    retired = [
        (str(row.id), str(row.call_id) if row.call_id is not None else None)
        for row in await session.execute(
            sa.update(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.root_call_id.in_(attempt_roots),
                sa.or_(
                    unanswered_read,
                    sa.and_(
                        ConversationPart.parent_call_id.is_(None),
                        sa.or_(
                            ConversationPart.part_type.in_(_PARTIAL_ROOT_OUTPUT_PART_TYPES),
                            # A validation result answers a response the retry discards with it.
                            sa.and_(
                                ConversationPart.part_type == SYSTEM_EVENT_PART_TYPE,
                                ConversationPart.extra_metadata["trigger_type"].astext
                                == SystemEventTriggerType.ARTIFACT_VALIDATION.value,
                            ),
                        ),
                    ),
                ),
                ConversationPart.replaced_at.is_(None),
            )
            .values(replaced_at=now)
            .returning(ConversationPart.id, ConversationPart.call_id)
            .execution_options(synchronize_session=False)
        )
    ]
    cleared_keys = [ConversationService.SCOPED_MEMORY_CHECKPOINTS_METADATA_KEY]
    checkpoint = conversation_metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
    covered_until = checkpoint.get("covered_until_seq") if isinstance(checkpoint, dict) else None
    if isinstance(covered_until, int) and covered_until >= user_seq:
        cleared_keys.append(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
    params: dict[str, Any] = {"now": now, "conversation_id": conversation_id}
    metadata_expr = "extra_metadata::jsonb"
    for index, key in enumerate(cleared_keys):
        params[f"key_{index}"] = key
        metadata_expr = f"({metadata_expr} - :key_{index})"
    await session.execute(
        sa.text(
            f"""
            UPDATE conversations
               SET extra_metadata = ({metadata_expr})::json,
                   replay_version = replay_version + 1,
                   append_seq = append_seq + 1,
                   structural_version = structural_version + 1,
                   updated_at = :now
             WHERE id = :conversation_id
            """  # noqa: S608  # QRY-5[bind-placeholder]: metadata_expr chains only ":key_N" bind placeholders built in the loop above
        ),
        params,
    )
    return retired
