# pyright: reportArgumentType=false
"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, NamedTuple, Protocol
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from app.endpoints.conversation_compression_jobs import (
    conversation_compression_result,
    fail_manual_compression_job,
    fail_manual_compression_job_best_effort,
    finish_manual_compression_job,
    manual_compression_job_id,
    manual_compression_job_payload,
    prepare_manual_compression_job,
)
from app.endpoints.conversations import _generate_title_background
from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
    require_user_or_scoped_machine_principal_any,
)
from app.endpoints.request_context import (
    resolve_request_tool_context_admin as _resolve_request_tool_context_admin,
    set_request_tool_context as _set_request_tool_context,
    set_resolved_request_tool_context as _set_resolved_request_tool_context,
)
from app.endpoints.shared import (
    AGENTFLOW_ERROR_CODE_HEADER,
    CALL_ID_MAX_LENGTH,
    CALL_ID_PATTERN,
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    ERROR_CODE_ALREADY_PROCESSED,
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_SEQ_RESERVATION_EXHAUSTED,
    ERROR_CODE_TURN_IN_FLIGHT,
    BaseAgentRequest,
    SubAgentCallRequest,
    ToolCallRequest,
    _inject_memory_reminders,
    _resolve_agent_db_id,
    collect_events_to_json,
    conflict_error,
    conversation_access_policy_to_grants,
    get_agent_by_id,
    get_agent_registry,
    logger,
    prompt_block_payloads_for_principal,
    recall_archival_for_memory_policy,
    recall_conversations_for_memory_policy,
    require_conversation_agent_scope,
    require_main_agent,
    require_sub_agent,
)
from app.middleware.auth0_middleware import Auth0User, get_current_principal, get_current_user, security

# Third-party / framework imports
from config.settings import (
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
    MAIN_AGENT_NAME,
    settings,
)
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
)
from framework.agents.display_name import resolve_agent_display_name
from framework.cancellation import cancel_call, is_call_active
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import (
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_skills,
    set_tool_approval_policies,
)
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    USER_VISIBLE_CHAT_ORIGIN_TYPES,
    AttachmentLinkingError,
    ConversationData,
    ConversationPartData,
    conversation_access_satisfies,
)
from framework.database.connection import get_database, set_current_tenant
from framework.execution.attachments import (
    build_user_content,
)
from framework.execution.request_preparation import (
    _build_request_context,
    _extract_personalization,
    _fetch_user_profile,
    _load_prompt_configs,
    _load_user_settings,
)
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.knowledge.query_media import build_retrieval_query_text
from framework.knowledge.search_models import SearchParams
from framework.llm.model_registry import normalize_supported_model_id
from framework.memory.sleep_time import schedule_memory_creation
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.observability.metrics import safe_increment
from framework.observability.tracing import tag_span
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.context_aggregation import build_llm_input_with_context_tags, build_turn_input_artifact
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    build_registered_prompt_blocks,
    filter_db_prompt_blocks_for_agent,
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
    runtime_db_prompt_blocks,
)
from framework.prompts.runtime_blocks import (
    add_system_blocks_to_request_context,
    add_user_blocks_to_request_context,
    build_user_turn_input_with_runtime_context,
    extract_runtime_user_context_blocks,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
)
from framework.prompts.system_context import conversation_summary_event
from framework.security.redaction import redact_text, redact_value
from framework.services import agent_chat_runtime
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_chat_error_classifier import (
    classification_from_error_info,
    enrich_error_info,
)
from framework.services.conversation_service import (
    SYSTEM_CHAT_ORIGIN_TYPE,
    WORKFLOW_CHAT_ORIGIN_TYPE,
    ConversationService,
)
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART
from framework.services.outbox_service import enqueue_outbox
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.tools.auth import require_tool_runtime_policy
from framework.tools.result_serialization import tool_result_to_jsonable
from framework.utils import detached_run_state
from framework.utils.async_tasks import fire_and_forget

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_call_id,
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_continuation_ids,
)
from framework.utils.request_dedup import (
    RequestLockLease,
    get_request_lock_owner_token,
    try_acquire_request_lock,
)
from framework.utils.sse import (
    DEFAULT_SSE_CONNECTION_TIMEOUT,
    SseSlotLease,
    acquire_sse_slot_or_503,
    create_sse_response,
    release_sse_slot,
    sse_slot_or_503,
    try_acquire_sse_slot,
)
from framework.vision import get_default_vision_model, supports_vision_model
from framework.vision.message_formatter import is_vision_file
from tools.conversations._render import format_conversation_recall_best_effort

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
)
internal_router = APIRouter(
    prefix="/internal/evals",
    tags=["agent-execution"],
)

# Per-task timeouts for the parallel pre-LLM gather. Critical tasks
# (conversation history, attachments) have no timeout; enrichment tasks
# degrade gracefully on timeout so the request proceeds without them.
_GATHER_TIMEOUT_CONTEXT_REFS = 8.0
_GATHER_TIMEOUT_KB_SEARCH = 10.0
_GATHER_TIMEOUT_CONTEXT_BLOCKS = 8.0
_GATHER_TIMEOUT_ARCHIVAL_RECALL = 5.0
_GATHER_TIMEOUT_CONVERSATION_RECALL = 5.0
# ``format_conversation_recall`` re-hydrates each matched conversation via
# ``Agent._rebuild_llm_history_from_parts`` (DB read per match). The recall
# search itself is bounded by ``_GATHER_TIMEOUT_CONVERSATION_RECALL`` above;
# this bounds the rendering step so a stalled DB connection on the rebuild
# side can't hang the turn either.
_FORMAT_TIMEOUT_CONVERSATION_RECALL = 5.0
_GATHER_TIMEOUT_USER_PROFILE = 5.0
_GATHER_TIMEOUT_PROMPT_CONFIGS = 5.0
_GATHER_TIMEOUT_AUTO_SKIP_PENDING_QUESTIONS = 2.0
# Non-stream callers abandon the request at their HTTP client timeout (the
# api journey engine waits 300s). The dedup lock must cover that whole window
# so duplicate submissions are rejected while the caller is still waiting,
# but must not outlive it: a post-timeout retry has to fall through to the
# already-processed replay (``in_progress`` until the shielded run finishes)
# instead of a 409. Completion still releases the lock eagerly.
NON_STREAM_REQUEST_LOCK_TTL_SEC = 300
# Grace window for a persisted user message that has no run row yet. The user
# message is persisted before the run row is created, so a dedup replay can
# momentarily observe a partless message for a turn that is genuinely still
# spinning up. Within this window we report it as ``running`` (the run row is
# about to appear); past it, the gap means the run row was never created — a
# crash between message persistence and run creation — so we report a
# non-running ``unknown`` status instead of wedging the message_id at
# ``in_progress: true`` forever, letting the client recover/resubmit. Sized to
# comfortably cover normal run-row creation latency without stranding a
# crashed turn for long.
NO_RUN_ROW_RUNNING_GRACE_SEC = 90
_DEFAULT_CONVERSATION_TITLE = "New Conversation"
MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS = 5.0
MANUAL_COMPRESSION_MAX_WAIT_SECONDS = 45.0
_CONVERSATION_PART_PKEY_CONSTRAINT = "conversation_parts_pkey"
_CONVERSATION_PART_SEQ_CONSTRAINT = "idx_cp_conversation_seq"
_USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS = 3

# Reserved lock-key segments for the dedup vocabulary. Real conversation and
# message ids are validated non-empty strings without these ``__agentflow_*__``
# shapes, so these sentinels cannot collide with a caller-supplied id.
# - ``_NEW_THREAD_LOCK_NAMESPACE`` slots into the conversation-id position so a
#   first-message retry (no conversation_id yet) is still deduped on its
#   message_id, instead of bypassing the lock and creating a second
#   conversation + double-billing. It is further qualified with the requesting
#   user's id (see ``_chat_request_lock_conversation_id``) so two different
#   users in one tenant who reuse the same client message_id don't collide.
# - ``_CONVERSATION_TURN_LOCK_MESSAGE`` slots into the message-id position to
#   key a conversation-scoped (message-id-independent) lock that serializes
#   turn submission on a single conversation.
_NEW_THREAD_LOCK_NAMESPACE = "__agentflow_new_thread__"
_CONVERSATION_TURN_LOCK_MESSAGE = "__agentflow_conversation_turn__"


def _chat_request_lock_conversation_id(requested_conversation_id: str | None, *, user_id: str) -> str:
    """Conversation segment for the per-turn dedup lock.

    Continuations key on their real conversation id — already globally
    unique, so no extra user segment is needed (and continuation access is
    authorized separately).

    First messages have no conversation id yet, so they key on the
    new-thread namespace. The namespace is qualified with the requesting
    user's id so two DIFFERENT users in the same tenant who happen to
    submit the same client-supplied ``message_id`` get independent locks.
    Without the user segment the lock key would be
    ``{tenant}:__agentflow_new_thread__:{message_id}`` and user B's first
    message would collide with user A's in-flight one and be rejected as a
    duplicate — a cross-user denial, not a real retry.
    """
    if requested_conversation_id is not None:
        return requested_conversation_id
    return f"{_NEW_THREAD_LOCK_NAMESPACE}:{user_id}"


class _UserMessageSeqCollision(Exception):
    """Raised when a user message insert loses the conversation seq race."""


def _is_user_message_duplicate_part(exc: IntegrityError) -> bool:
    return sqlstate(exc) == PG_UNIQUE_VIOLATION and constraint_name(exc) == _CONVERSATION_PART_PKEY_CONSTRAINT


def _is_user_message_seq_collision(exc: IntegrityError) -> bool:
    return sqlstate(exc) == PG_UNIQUE_VIOLATION and constraint_name(exc) == _CONVERSATION_PART_SEQ_CONSTRAINT


async def _with_timeout(coro, timeout_sec: float, default, label: str):
    """Run a coroutine with a timeout, returning *default* on expiry."""
    return (await _with_timeout_tracked(coro, timeout_sec, default, label)).value


class _GatherOutcome(NamedTuple):
    """A pre-LLM gather result plus whether it degraded to its fallback.

    ``degraded`` distinguishes "timed out / failed, fell back to the default"
    from "succeeded and happened to return an empty default" — the two are
    indistinguishable from the returned value alone (both ``{}`` / ``[]``),
    yet only the former should raise a context-loading warning to the model.
    """

    value: Any
    degraded: bool


async def _with_timeout_tracked(coro, timeout_sec: float, default, label: str) -> _GatherOutcome:
    """Like :func:`_with_timeout`, but also reports timeout degradation.

    Returns ``degraded=True`` when the coroutine timed out, so the caller can
    surface the otherwise-silent enrichment loss as a context-loading warning
    instead of letting the model answer with a gutted system prompt. Exactly
    like :func:`_with_timeout`, non-timeout exceptions propagate: an outright
    failure of a pre-LLM gather task fails the turn loudly rather than
    silently degrading it.
    """
    try:
        return _GatherOutcome(await asyncio.wait_for(coro, timeout=timeout_sec), False)
    except asyncio.TimeoutError:
        logger.warning(f"Pre-LLM gather task '{label}' timed out after {timeout_sec:.1f}s — proceeding without it")
        return _GatherOutcome(default, True)


async def _cancel_and_drain_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancel started tasks and observe their results before the caller exits."""
    if not tasks:
        return
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _gather_or_cancel(tasks: list[asyncio.Task[Any]]) -> list[Any]:
    try:
        return await asyncio.gather(*tasks)
    except (asyncio.CancelledError, Exception):
        await _cancel_and_drain_tasks(tasks)
        raise


def _prompt_config_for_agent(prompt_configs: Any, agent: Any) -> dict[str, Any] | None:
    if not isinstance(prompt_configs, dict):
        return None
    agent_id = getattr(agent, "_db_agent_id", None)
    if not isinstance(agent_id, str) or not agent_id:
        return None
    config = prompt_configs.get(agent_id)
    return config if isinstance(config, dict) else None


async def _load_child_sub_agents(parent_agent: Any) -> list[tuple[str, Any]]:
    try:
        sub_agent_ids = list(parent_agent.list_sub_agent_ids())
    except AttributeError:
        return []
    if not sub_agent_ids:
        return []

    results = await _with_timeout(
        asyncio.gather(
            *(parent_agent.get_sub_agent(sub_agent_id) for sub_agent_id in sub_agent_ids),
            return_exceptions=True,
        ),
        _GATHER_TIMEOUT_CONTEXT_BLOCKS,
        [],
        "sub_agent_prompt_block_agent_load",
    )
    loaded: list[tuple[str, Any]] = []
    for sub_agent_id, result in zip(sub_agent_ids, results, strict=False):
        if isinstance(result, BaseException):
            logger.warning(f"Could not preload prompt blocks for sub-agent {sub_agent_id!r}: {result}")
            continue
        if result is not None:
            loaded.append((sub_agent_id, result))
    return loaded


async def _build_prompt_block_sources_for_agent(
    agent: Any,
    *,
    prompt_configs: Any,
    preload_only: bool,
    label: str,
    db_prompt_blocks: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    if getattr(agent, "_db_agent_id", None):
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)
    prompt_config = None if preload_only else _prompt_config_for_agent(prompt_configs, agent)
    fallback_db_prompt_blocks = (
        filter_db_prompt_blocks_for_agent(db_prompt_blocks, agent.name, include_disabled=True)
        if db_prompt_blocks is not None
        else []
    )
    try:
        build_kwargs: dict[str, Any] = {
            "registry": prompt_block_registry,
            "preload_only": preload_only,
            "prompt_config": prompt_config if isinstance(prompt_config, dict) else None,
        }
        if db_prompt_blocks is not None:
            build_kwargs["db_prompt_blocks"] = db_prompt_blocks
        return await _with_timeout(
            build_registered_prompt_blocks(agent.name, **build_kwargs),
            _GATHER_TIMEOUT_CONTEXT_BLOCKS,
            (None, fallback_db_prompt_blocks),
            label,
        )
    except Exception as exc:  # noqa: BLE001 - prompt blocks are non-critical pre-LLM context
        logger.warning(f"Prompt block preload failed for agent {agent.name!r}: {exc}")
        return None, fallback_db_prompt_blocks


async def _build_prompt_block_sources_for_agent_and_children(
    agent: Any,
    *,
    prompt_configs: Any,
    preload_only: bool,
    label: str,
    db_prompt_blocks: list[dict[str, Any]],
) -> tuple[tuple[Any, list[dict[str, Any]]], list[tuple[Any, str, Any]]]:
    root_source = await _build_prompt_block_sources_for_agent(
        agent,
        prompt_configs=prompt_configs,
        preload_only=preload_only,
        label=label,
        db_prompt_blocks=db_prompt_blocks,
    )
    child_agents = await _load_child_sub_agents(agent)
    if not child_agents:
        return root_source, []

    child_tasks = [
        asyncio.create_task(
            _build_prompt_block_sources_for_agent(
                sub_agent,
                prompt_configs=prompt_configs,
                preload_only=preload_only,
                label=f"{label}:{sub_agent.name}",
                db_prompt_blocks=db_prompt_blocks,
            )
        )
        for _sub_agent_id, sub_agent in child_agents
    ]
    child_results = await asyncio.gather(*child_tasks)
    child_snapshots = [
        (sub_agent, sub_agent_id, child_source[0])
        for (sub_agent_id, sub_agent), child_source in zip(child_agents, child_results, strict=False)
    ]
    return root_source, child_snapshots


async def _init_authenticated_request(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str,
) -> tuple[dict[str, Any], Any]:
    """Common request init: set tool context, load user settings + agent in parallel.

    Returns (user_settings, agent).
    """
    set_current_tenant(current_user.tenant_name)
    user_settings, agent, is_tenant_admin = await asyncio.gather(
        _load_user_settings(current_user.auth0_user_id),
        get_agent_by_id(agent_id),
        _resolve_request_tool_context_admin(current_user),
    )
    _set_resolved_request_tool_context(
        current_user=current_user,
        credentials=credentials,
        is_tenant_admin=is_tenant_admin,
    )
    return user_settings, agent


def _apply_user_setting_defaults(
    request: Any,
    user_settings: dict[str, Any],
    *,
    include_model: bool,
) -> None:
    """Apply persisted per-user chat defaults unless the request overrides them."""
    if include_model and not request.model:
        selected_model = user_settings.get("model", {}).get("selectedModel")
        if selected_model is not None:
            request.model = normalize_supported_model_id(selected_model, field_name="settings.model.selectedModel")

    general_settings = user_settings.get("general", {})
    if request.reasoning_effort is None:
        settings_effort = general_settings.get("reasoningEffort")
        if settings_effort is not None:
            request.reasoning_effort = settings_effort
    if request.reasoning_summary is None:
        settings_summary = general_settings.get("reasoningSummary")
        if settings_summary is not None:
            request.reasoning_summary = settings_summary


def _apply_main_agent_personalization(
    request: Any,
    personalization_data: dict[str, str] | None,
) -> dict[str, str] | None:
    """Keep prompt personalization and provider-native text verbosity aligned."""
    request_voice = getattr(request, "voice", None)
    request_style = getattr(request, "style", None)
    request_verbosity = getattr(request, "verbosity", None)
    if personalization_data is None and request_voice is None and request_style is None and request_verbosity is None:
        return None

    aligned = dict(personalization_data or {})
    if request_voice is not None:
        aligned["voice"] = request_voice
    if request_style is not None:
        aligned["style"] = request_style
    if request_verbosity is None:
        stored_verbosity = aligned.get("verbosity")
        if stored_verbosity is not None:
            request.verbosity = stored_verbosity
    else:
        aligned["verbosity"] = request_verbosity
    return aligned


async def _persist_user_message(
    *,
    conversation_id: str,
    message_id: str,
    content: str,
    seq: int,
    log_label: str,
    enrichment_data: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    turn_input: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
) -> None:
    """Persist the raw user message and link attachments."""
    try:
        add_message_kwargs: dict[str, Any] = {
            "conversation_id": conversation_id,
            "content": content,
            "seq": seq,
            "part_id": message_id,
        }
        if enrichment_data is not None:
            add_message_kwargs["enrichment_data"] = enrichment_data
        if extra_metadata is not None:
            add_message_kwargs["extra_metadata"] = extra_metadata
        if turn_input is not None:
            add_message_kwargs["turn_input"] = turn_input
        if attachment_ids:
            add_message_kwargs["attachment_ids"] = attachment_ids

        await ConversationService.add_user_message_part(**add_message_kwargs)
    except IntegrityError as e:
        db_sqlstate = sqlstate(e)
        db_constraint = constraint_name(e)
        if _is_user_message_seq_collision(e):
            logger.warning(
                f"User message conversation seq collision conversation_id={conversation_id} "
                f"message_id={message_id} seq={seq} constraint={db_constraint} sqlstate={db_sqlstate}; "
                "will retry with a fresh reserved seq",
                exc_info=True,
            )
            raise _UserMessageSeqCollision() from e

        if not _is_user_message_duplicate_part(e):
            logger.error(
                f"Failed to persist {log_label} user message due to database integrity error "
                f"conversation_id={conversation_id} message_id={message_id} seq={seq} "
                f"constraint={db_constraint} sqlstate={db_sqlstate}",
                exc_info=True,
            )
            raise

        logger.info(
            f"Duplicate user message part conversation_id={conversation_id} message_id={message_id} "
            f"constraint={db_constraint} sqlstate={db_sqlstate}; treating request as already processed"
        )
        raise conflict_error(
            error_code=ERROR_CODE_ALREADY_PROCESSED,
            message=(
                "Message has already been processed. Reconnect to "
                f"/api/v1/conversations/{conversation_id}/stream or fetch conversation history."
            ),
            extra={"conversation_id": conversation_id, "message_id": message_id},
        ) from e
    except AttachmentLinkingError as e:
        logger.error(
            f"Failed to link attachments to user message conversation_id={conversation_id} "
            f"message_id={message_id} attachment_ids={list(e.attachment_ids)}"
        )
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Failed to persist {log_label} user message conversation_id={conversation_id} "
            f"message_id={message_id} error={e}",
            exc_info=True,
        )
        raise


async def _reserve_seq_and_persist_user_message(
    *,
    conversation_id: str | None,
    message_id: str | None,
    content: str,
    log_label: str,
    enrichment_data: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    turn_input: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
) -> int:
    """Reserve sequence range and persist the user message + link attachments.

    Both the seq reservation and the DB write are awaited to guarantee the
    message is persisted before the agent starts processing.
    """
    initial_seq = (
        await ConversationService.reserve_conversation_part_seq_block(conversation_id) if conversation_id else 0
    )

    if conversation_id and message_id:
        seq_to_persist = initial_seq
        for attempt in range(1, _USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS + 1):
            try:
                await _persist_user_message(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    content=content,
                    seq=seq_to_persist,
                    log_label=log_label,
                    enrichment_data=enrichment_data,
                    extra_metadata=extra_metadata,
                    turn_input=turn_input,
                    attachment_ids=attachment_ids,
                )
                initial_seq = seq_to_persist + 1
                break
            except _UserMessageSeqCollision as exc:
                if attempt >= _USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS:
                    safe_increment(
                        "conversation.user_message_seq_collision.exhausted",
                        tags=[
                            f"attempts:{attempt}",
                            f"error_code:{ERROR_CODE_SEQ_RESERVATION_EXHAUSTED}",
                        ],
                    )
                    logger.error(
                        f"Exhausted user message seq collision retries conversation_id={conversation_id} "
                        f"message_id={message_id} attempts={attempt} last_seq={seq_to_persist} "
                        f"error_code={ERROR_CODE_SEQ_RESERVATION_EXHAUSTED}",
                        exc_info=True,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail=(
                            f"{ERROR_CODE_SEQ_RESERVATION_EXHAUSTED}: "
                            "Could not reserve a conversation message sequence after multiple attempts. "
                            "Retry the request."
                        ),
                        headers={
                            AGENTFLOW_ERROR_CODE_HEADER: ERROR_CODE_SEQ_RESERVATION_EXHAUSTED,
                        },
                    ) from exc

                recovered_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id)
                logger.warning(
                    f"Recovered user message seq collision conversation_id={conversation_id} "
                    f"message_id={message_id} attempt={attempt} original_seq={seq_to_persist} "
                    f"recovered_seq={recovered_seq}"
                )
                seq_to_persist = recovered_seq

    return initial_seq


def _build_persisted_turn_input(
    content: Any,
    *,
    request_context: RuntimeContext,
    runtime_prompt_groups: Any,
    registered_prompt_groups: Any | None = None,
    reminder_blocks: list[str] | None = None,
) -> dict[str, Any]:
    """Build hidden replay input for the exact turn context added at runtime.

    The user-facing transcript remains the raw user message. Runtime prompt
    blocks that are injected on the active user message are persisted here so
    future history rebuilds can show the model the same per-turn context.
    """
    prefixes = list(runtime_prompt_groups.sorted_user_prefixes())
    reminders = list(runtime_prompt_groups.sorted_user_reminders())
    if registered_prompt_groups is not None:
        prefixes.extend(registered_prompt_groups.sorted_user_prefixes())
        reminders.extend(registered_prompt_groups.sorted_user_reminders())
    if reminder_blocks:
        reminders.extend(reminder_blocks)
    replay_content = build_user_turn_input_with_runtime_context(
        content,
        prefixes=prefixes,
        context_blocks=extract_runtime_user_context_blocks(request_context),
        reminders=reminders,
    )
    return build_turn_input_artifact(replay_content)


def _build_runtime_kwargs(
    request: Any,
    *,
    include_capability_overrides: bool = False,
    include_llm_overrides: bool = False,
) -> dict[str, Any]:
    """Build execution kwargs with normalized per-endpoint overrides."""
    kwargs = build_execution_kwargs(
        request,
        include_capabilities=False,
        include_llm_overrides=include_llm_overrides,
    )

    if include_capability_overrides:
        kwargs.update(build_capability_overrides(request))

    if include_llm_overrides:
        if request.reasoning_effort is not None:
            kwargs["reasoning_effort"] = request.reasoning_effort
        if request.reasoning_summary is not None:
            kwargs["reasoning_summary"] = request.reasoning_summary
        if request.tool_choice is not None:
            kwargs["tool_choice"] = request.tool_choice

    for field in ("voice", "style", "verbosity"):
        value = getattr(request, field, None)
        if value is not None:
            kwargs[field] = value

    return kwargs


async def _ensure_runtime_call_id_available(call_id: str) -> None:
    if await is_call_active(call_id):
        raise HTTPException(status_code=409, detail=f"Active call_id already exists: {call_id}")


def _runtime_call_id(request: Any, prefix: str) -> str:
    """Generate a server-side runtime call id for cancellation tracking.

    Client-supplied ``request.call_id`` values are validated for shape but
    never used as the runtime cancellation handle — they are treated as
    informational ``client_call_id`` only. This keeps the cancellation
    namespace under server control so a malicious client cannot collide
    with another in-flight execution's handle.
    """
    requested_call_id = getattr(request, "call_id", None)
    if requested_call_id is not None:
        if not isinstance(requested_call_id, str):
            raise HTTPException(status_code=422, detail="call_id must be a string")
        if not requested_call_id:
            raise HTTPException(status_code=422, detail="call_id must be a non-empty string")
        if len(requested_call_id) > CALL_ID_MAX_LENGTH:
            raise HTTPException(status_code=422, detail=f"call_id must be {CALL_ID_MAX_LENGTH} characters or fewer")
        if not CALL_ID_PATTERN.fullmatch(requested_call_id):
            raise HTTPException(
                status_code=422,
                detail="call_id may only contain letters, numbers, underscores, hyphens, periods, and colons",
            )
    return build_call_id(prefix)


def _direct_tool_idempotency_key(request: ToolCallRequest, idempotency_key_header: str | None) -> str | None:
    if request.idempotency_key is not None:
        return request.idempotency_key
    if idempotency_key_header is None:
        return None
    if not idempotency_key_header:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be a non-empty string")
    if idempotency_key_header != idempotency_key_header.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key cannot include leading or trailing whitespace")
    return idempotency_key_header


def _reject_direct_tool_non_blocking(request: ToolCallRequest) -> None:
    """Direct tool execution is synchronous; background dispatch belongs to agent tool calls."""
    if "blocking" in request.arguments and request.arguments["blocking"] is not True:
        raise HTTPException(
            status_code=400,
            detail="Direct tool execution only supports blocking=true; omit blocking or set it to true.",
        )


def _effective_enable_query_rewrite(request: Any) -> bool:
    retrieval_options = getattr(request, "retrieval_options", None)
    if retrieval_options and retrieval_options.enable_query_rewrite is not None:
        return retrieval_options.enable_query_rewrite
    return bool(getattr(request, "enable_query_rewrite", False))


def _build_retrieval_search_params(
    request: Any,
    *,
    query_text: str,
    conversation_history: list[dict[str, Any]] | None = None,
) -> SearchParams:
    retrieval_options = getattr(request, "retrieval_options", None)
    if retrieval_options:
        return retrieval_options.to_search_params(
            query=query_text,
            default_top_k=DEFAULT_RETRIEVAL_TOP_K,
            default_search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
            default_similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
            fallback_enable_query_rewrite=getattr(request, "enable_query_rewrite", False),
            conversation_history=conversation_history,
        )

    return SearchParams(
        query=query_text,
        top_k=DEFAULT_RETRIEVAL_TOP_K,
        search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
        similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
        enable_query_rewrite=_effective_enable_query_rewrite(request),
        conversation_history=conversation_history,
    )


ContextLoadingWarningSource = Literal["context_refs", "knowledge_bases", "system_prompt"]
ContextLoadingWarningCode = Literal[
    "resolution_failed",
    "resolution_timeout",
    "search_failed",
    "search_timeout",
    "prompt_blocks_degraded",
    "prompt_config_degraded",
]


class ContextLoadingWarning(NamedTuple):
    source: ContextLoadingWarningSource
    code: ContextLoadingWarningCode
    message: str
    requested_count: int | None = None

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": self.source,
            "code": self.code,
            "message": self.message,
        }
        if self.requested_count is not None:
            payload["requested_count"] = self.requested_count
        return payload


class ContextResolutionOutcome(NamedTuple):
    entities: list[dict[str, Any]]
    warnings: list[ContextLoadingWarning]


class KnowledgeSearchOutcome(NamedTuple):
    results: dict[str, Any] | None
    warnings: list[ContextLoadingWarning]


async def _resolve_context_refs_best_effort(
    context_refs: list[dict[str, Any]] | None,
    *,
    failure_label: str,
) -> ContextResolutionOutcome:
    requested_count = len(context_refs) if context_refs else None
    try:
        if not context_refs:
            return ContextResolutionOutcome([], [])
        return ContextResolutionOutcome(await resolve_entities(context_refs), [])
    except Exception as e:  # noqa: BLE001 — non-fatal; entity resolution can fail for many reasons
        logger.warning(f"{failure_label} failed (non-fatal): {e}")
        return ContextResolutionOutcome(
            [],
            [
                ContextLoadingWarning(
                    source="context_refs",
                    code="resolution_failed",
                    message="Selected context references could not be loaded for this turn.",
                    requested_count=requested_count,
                )
            ],
        )


async def _search_knowledge_bases_best_effort(
    request: BaseAgentRequest,
    allowed_kb_ids: list[str] | None,
    *,
    conversation_history_for_rewrite: list[dict[str, Any]] | None,
    failure_label: str,
    image_contents: list[dict[str, Any]] | None = None,
) -> KnowledgeSearchOutcome:
    if not allowed_kb_ids:
        return KnowledgeSearchOutcome(None, [])
    try:
        query_text = await build_retrieval_query_text(
            request.message,
            image_contents or [],
            model=request.model,
        )
        search_params = _build_retrieval_search_params(
            request,
            query_text=query_text,
            conversation_history=(
                conversation_history_for_rewrite if _effective_enable_query_rewrite(request) else None
            ),
        )
        search_result = await search_knowledge_bases_by_ids(
            kb_ids=allowed_kb_ids,
            params=search_params,
            limit=search_params.top_k,
        )
        if search_result.get("results") and search_result["total_results"] > 0:
            return KnowledgeSearchOutcome(search_result, [])
    except HTTPException:
        # Surface user-facing errors verbatim (e.g. the 409 raised by
        # `raise_if_any_website_requires_refresh` when a website KB needs a
        # recrawl). The explicit re-raise keeps the broad `except Exception`
        # below from swallowing the 409 as a non-fatal warning.
        raise
    except Exception as e:  # noqa: BLE001 — non-fatal; vector DB can raise varied errors
        # Warn whenever a search fails, regardless of how the KBs were
        # selected. The agent's own configured KBs degrade just as silently
        # as an explicit request.knowledge_bases selection — without the
        # warning the model answers confidently with no retrieval.
        logger.warning(f"{failure_label} failed (non-fatal): {e}")
        return KnowledgeSearchOutcome(
            None,
            [
                ContextLoadingWarning(
                    source="knowledge_bases",
                    code="search_failed",
                    message="Selected knowledge bases could not be searched for this turn.",
                    requested_count=len(allowed_kb_ids),
                )
            ],
        )
    return KnowledgeSearchOutcome(None, [])


def _context_loading_timeout_warning(
    source: ContextLoadingWarningSource,
    *,
    requested_count: int | None = None,
) -> ContextLoadingWarning:
    if source == "context_refs":
        return ContextLoadingWarning(
            source="context_refs",
            code="resolution_timeout",
            message="Selected context references timed out before they could be loaded for this turn.",
            requested_count=requested_count,
        )
    if source == "knowledge_bases":
        return ContextLoadingWarning(
            source="knowledge_bases",
            code="search_timeout",
            message="Selected knowledge bases timed out before they could be searched for this turn.",
            requested_count=requested_count,
        )
    raise ValueError(f"Unsupported context warning source: {source}")


def _context_loading_warning_block(warnings: list[ContextLoadingWarning]) -> str | None:
    if not warnings:
        return None
    lines = ["<context_loading_warnings>"]
    for warning in warnings:
        lines.append(f"- {warning.source} ({warning.code}): {warning.message}")
    lines.append("</context_loading_warnings>")
    return "\n".join(lines)


def _prepare_enriched_llm_input(
    request: BaseAgentRequest,
    *,
    kb_results: dict[str, Any] | None,
    file_contents: list[dict[str, Any]],
    all_entities: list[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None, bool]:
    """Build context-tagged text and choose a vision model when needed."""
    has_images = any(is_vision_file(content) for content in file_contents)
    if has_images and (not request.model or not supports_vision_model(request.model)):
        request.model = get_default_vision_model()

    llm_input = request.message
    enrichment_data: dict[str, Any] | None = None
    if kb_results or file_contents or all_entities:
        packed = build_llm_input_with_context_tags(
            message=llm_input,
            kb_results=kb_results,
            file_contents=file_contents,
            entities=all_entities,
        )
        llm_input = packed.llm_input
        enrichment_data = packed.enrichment_data
    return llm_input, enrichment_data, has_images


def _select_chat_vision_payload_inclusion(
    request: BaseAgentRequest,
    attachment_metadata: list[dict[str, Any]],
) -> bool:
    """Return whether chat attachment fetches should include transient image bytes."""
    has_image_attachments = any(is_vision_file({"metadata": metadata}) for metadata in attachment_metadata)
    if not has_image_attachments:
        return False

    if not request.model or not supports_vision_model(request.model):
        request.model = get_default_vision_model()

    return bool(request.model and supports_vision_model(request.model))


def _conversation_history_for_query_rewrite(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Use already-authorized rebuilt history as query-rewrite context."""
    rewrite_history: list[dict[str, Any]] = []
    for message in history or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            rewrite_history.append({"role": role, "content": content})
    return rewrite_history[-ConversationService.REWRITE_HISTORY_TURNS :]


def _conversation_origin_from_request(
    request: Any,
    *,
    default_origin_type: str,
    default_surface: str | None = None,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Build conversation origin fields from already-validated request data."""
    request_origin_type = getattr(request, "origin_type", None)
    origin_type = default_origin_type if request_origin_type is None else request_origin_type
    origin_id = getattr(request, "origin_id", None)
    origin_metadata = dict(getattr(request, "origin_metadata", None) or {})
    if default_surface and "surface" not in origin_metadata:
        origin_metadata["surface"] = default_surface
    return origin_type, origin_id, origin_metadata or None


def _conversation_context_refs_from_request(request: Any) -> list[dict[str, Any]] | None:
    context_refs = getattr(request, "context_refs", None)
    if context_refs is None:
        return None
    return [dict(ref) for ref in context_refs]


def _conversation_creation_payload_from_request(
    request: Any,
    *,
    default_origin_type: str,
    default_surface: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str | None, dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]] | None]:
    origin_type, origin_id, origin_metadata = _conversation_origin_from_request(
        request,
        default_origin_type=default_origin_type,
        default_surface=default_surface,
    )
    metadata: dict[str, Any] = {
        "auto_created": True,
        "first_message_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    access_grants = conversation_access_policy_to_grants(
        getattr(request, "conversation_access", None),
        tenant_grant_source=CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
        share_grant_source=CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    )
    return (
        metadata,
        origin_type,
        origin_id,
        origin_metadata,
        access_grants,
        _conversation_context_refs_from_request(request),
    )


def _managed_access_grant_sources_for_request(request: Any) -> frozenset[str] | None:
    if getattr(request, "conversation_access", None) is None:
        return None
    return CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES


# Memory-write suppression fallback: origin types whose kickoff turn carries no
# human-typed message, used only when ``request.automated`` is unset. This is a
# separate axis from titling — titling keys off conversation visibility (see
# ``USER_VISIBLE_CHAT_ORIGIN_TYPES``), so ``workflow_chat`` appears in both sets
# for different reasons: it is user-visible (gets a title) yet its autonomous
# kickoff turn is machine-authored (no memory write by default).
_MEMORY_SUPPRESSED_BY_DEFAULT_ORIGIN_TYPES = frozenset({SYSTEM_CHAT_ORIGIN_TYPE, WORKFLOW_CHAT_ORIGIN_TYPE})


def _should_auto_title(origin_type: str | None) -> bool:
    """Whether a conversation of this origin is surfaced in the chat UI.

    User-visible conversations need a human-readable title so they are
    findable; headless origins (system jobs, raw API surfaces) do not.
    """
    return origin_type in USER_VISIBLE_CHAT_ORIGIN_TYPES


def _resolve_automated_turn(request: BaseAgentRequest, origin_type: str | None) -> bool:
    """Whether THIS turn was machine-initiated (no human author).

    Honors the explicit per-turn ``request.automated`` flag. When unset, falls
    back to the conservative origin-based inference so today's behavior — no
    memory writes for workflow/system kickoffs — is preserved until callers
    send the flag.
    """
    if request.automated is not None:
        return request.automated
    return origin_type in _MEMORY_SUPPRESSED_BY_DEFAULT_ORIGIN_TYPES


class _ToolCatalogResolver(Protocol):
    def resolve_selected_tool_names(self, selected_tools: list[str] | None) -> set[str]: ...


def _resolve_selected_tools_for_request(tool_catalog: _ToolCatalogResolver, request: BaseAgentRequest) -> set[str]:
    """Resolve ``request.selected_tools`` to enabled tool names, raising 400 on unknowns.

    A ``None``/empty selection resolves to the agent's full enabled catalog —
    the same set ``tool_choice`` and ``tool_approval_policies`` validate
    against.
    """
    try:
        return tool_catalog.resolve_selected_tool_names(request.selected_tools)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _request_needs_tool_resolution(request: BaseAgentRequest) -> bool:
    """Whether any tool-selection field requires resolving the catalog.

    When the request carries no ``selected_tools``, a non-auto ``tool_choice``,
    or ``tool_approval_policies``, there is nothing to validate against the
    catalog — skip the resolution entirely so an unconfigured turn never
    touches the catalog.
    """
    return bool(
        request.selected_tools
        or (request.tool_choice is not None and request.tool_choice != "auto")
        or request.tool_approval_policies is not None
    )


def _resolve_and_validate_tools(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: Auth0User,
) -> str | dict[str, list[str]] | None:
    """Resolve the selected-tool catalog once and run every tool-gate check.

    Validates ``selected_tools``, ``tool_choice``, and binds
    ``tool_approval_policies`` against a single catalog resolution, returning
    the resolved approval-policy context (or ``None``). Resolution is skipped
    when the request configures none of those fields.
    """
    if not _request_needs_tool_resolution(request):
        return None
    selected_tool_names = _resolve_selected_tools_for_request(tool_catalog, request)
    _validate_tool_choice_for_request(tool_catalog, request, selected_tool_names)
    return _bind_tool_approval_policies(tool_catalog, request, current_user, selected_tool_names)


def _tool_choice_function_name(tool_choice: str | dict[str, Any] | None) -> str | None:
    if not isinstance(tool_choice, dict):
        return None
    function = tool_choice.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    return name if isinstance(name, str) else None


def _validate_tool_choice_for_request(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    available_tool_names: set[str],
) -> None:
    if request.tool_choice is None or request.tool_choice == "auto":
        return
    if not available_tool_names:
        raise HTTPException(status_code=422, detail="tool_choice requires at least one enabled tool")
    if request.tool_choice == "required":
        return

    function_name = _tool_choice_function_name(request.tool_choice)
    if function_name is None:
        raise HTTPException(status_code=422, detail="tool_choice function choice is malformed")
    try:
        resolved_tool_names = tool_catalog.resolve_selected_tool_names([function_name])
    except ValueError:
        resolved_tool_names = set()
    if not resolved_tool_names:
        raise HTTPException(status_code=422, detail=f"tool_choice references unknown tool: {function_name}")
    if not resolved_tool_names <= available_tool_names:
        raise HTTPException(
            status_code=422,
            detail=f"tool_choice references a tool excluded by selected_tools: {function_name}",
        )


def _resolve_policy_tool_names(
    tool_catalog: _ToolCatalogResolver, tool_names: list[str], *, field_name: str
) -> set[str]:
    resolved: set[str] = set()
    unresolved: list[str] = []
    for tool_name in tool_names:
        try:
            names = tool_catalog.resolve_selected_tool_names([tool_name])
        except ValueError:
            names = set()
        if not names:
            unresolved.append(tool_name)
        resolved.update(names)
    if unresolved:
        raise HTTPException(status_code=400, detail=f"{field_name} contains unknown tools: {sorted(unresolved)}")
    return resolved


def _bind_tool_approval_policies(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: Auth0User,
    selected_tool_names: set[str],
) -> str | dict[str, list[str]] | None:
    policy = request.tool_approval_policies
    if policy is None:
        return None
    if current_user.principal_type != "machine":
        raise HTTPException(
            status_code=403,
            detail="tool_approval_policies can only be set by trusted workflow execution.",
        )
    if isinstance(policy, str):
        set_tool_approval_policies(policy)
        return policy

    always_require_approval = _resolve_policy_tool_names(
        tool_catalog,
        policy.always.tool_names if policy.always else [],
        field_name="tool_approval_policies.always.tool_names",
    )
    never_require_approval = _resolve_policy_tool_names(
        tool_catalog,
        policy.never.tool_names if policy.never else [],
        field_name="tool_approval_policies.never.tool_names",
    )
    conflict = always_require_approval & never_require_approval
    if conflict:
        raise HTTPException(
            status_code=400,
            detail=f"tool_approval_policies contains conflicting tools: {sorted(conflict)}",
        )
    unavailable_tools = (always_require_approval | never_require_approval) - selected_tool_names
    if unavailable_tools:
        raise HTTPException(
            status_code=400,
            detail=f"tool_approval_policies can only reference enabled tools: {sorted(unavailable_tools)}",
        )

    resolved_policy: dict[str, list[str]] = {}
    if always_require_approval:
        resolved_policy["always"] = sorted(always_require_approval)
    if never_require_approval:
        resolved_policy["never"] = sorted(never_require_approval)
    set_tool_approval_policies(resolved_policy)
    return resolved_policy


def _conversation_needs_auto_title(conversation: Any) -> bool:
    title = getattr(conversation, "title", None)
    if title is None:
        return True
    if not isinstance(title, str):
        return False
    normalized = title.strip()
    return not normalized or normalized == _DEFAULT_CONVERSATION_TITLE


class ConversationResolveResult(NamedTuple):
    was_created: bool
    conversation: ConversationData


class ChatRunPreparation(NamedTuple):
    agent_input: Any
    request_context: RuntimeContext
    conversation_history: Any
    conversation_history_seq_map: Any
    preloaded_last_response: tuple[str, str] | None
    should_auto_title: bool
    schedule_memory: bool
    initial_seq: int


async def _resolve_or_create_conversation(
    *,
    requested_conversation_id: str | None,
    current_user: Auth0User,
    agent_id: str,
    title: str = "New Conversation",
    metadata: dict[str, Any] | None = None,
    origin_type: str,
    origin_id: str | None = None,
    origin_metadata: dict[str, Any] | None = None,
    access_grants: list[dict[str, Any]] | None = None,
    context_refs: list[dict[str, Any]] | None = None,
    managed_access_grant_sources: frozenset[str] | None = None,
) -> ConversationResolveResult:
    """Resolve a conversation handle for a request, creating it when absent.

    Continuations require editor access because this path appends a new turn.
    """
    if requested_conversation_id is not None:
        existing = await ConversationService.get_conversation(
            requested_conversation_id,
            user_id=current_user.auth0_user_id,
        )
        if existing is None or not conversation_access_satisfies(existing.access_level, "editor"):
            raise HTTPException(
                status_code=404,
                detail=f"Conversation {requested_conversation_id} not found.",
            )
        require_conversation_agent_scope(existing, agent_id)
        return ConversationResolveResult(was_created=False, conversation=existing)

    if origin_id is not None:
        conv, was_created = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id=current_user.auth0_user_id,
            origin_type=origin_type,
            origin_id=origin_id,
            title=title,
            agent_id=agent_id,
            metadata=metadata,
            origin_metadata=origin_metadata,
            access_grants=access_grants,
            context_refs=context_refs,
        )
        if not was_created:
            await require_conversation_access(conv.id, current_user.auth0_user_id, required_access_level="editor")
            require_conversation_agent_scope(conv, agent_id)
            if managed_access_grant_sources:
                await ConversationService.sync_managed_access_grants(
                    conversation_id=conv.id,
                    access_grants=access_grants,
                    managed_sources=managed_access_grant_sources,
                )
            if context_refs is not None:
                await ConversationService.sync_context_refs(
                    conversation_id=conv.id,
                    context_refs=context_refs,
                )
        return ConversationResolveResult(was_created=was_created, conversation=conv)

    conv = await ConversationService.create_conversation(
        owner_user_id=current_user.auth0_user_id,
        title=title,
        agent_id=agent_id,
        metadata=metadata,
        origin_type=origin_type,
        origin_id=origin_id,
        origin_metadata=origin_metadata,
        access_grants=access_grants,
        context_refs=context_refs,
    )
    return ConversationResolveResult(was_created=True, conversation=conv)


async def _agent_text_response_payload(conversation_id: str, root_call_id: str | None) -> dict[str, Any]:
    if not root_call_id:
        return {}
    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        part_type=AGENT_TEXT_PART_TYPE,
        root_call_id=root_call_id,
    )
    assistant_parts = [part for part in sorted(parts, key=lambda p: p.seq) if part.part_type == AGENT_TEXT_PART_TYPE]
    assistant_message = "\n\n".join((part.content or "").strip() for part in assistant_parts if part.content).strip()
    if not assistant_message:
        return {}
    return {
        "assistant_message": assistant_message,
        "assistant_part_id": assistant_parts[-1].id if assistant_parts else None,
    }


def _workflow_node_key_from_origin_metadata(origin_metadata: dict[str, Any] | None) -> str | None:
    if not isinstance(origin_metadata, dict):
        return None
    node_key = origin_metadata.get("node_key")
    if not isinstance(node_key, str) or not node_key or node_key != node_key.strip():
        return None
    return node_key


def _is_exact_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _has_optional_exact_str(handle: dict[str, Any], key: str) -> bool:
    return key not in handle or _is_exact_non_empty_str(handle.get(key))


def _compact_action_handle(handle: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in handle.items() if value is not None}


def _workflow_action_handle_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    action_handle = payload.get("action_handle")
    if not isinstance(action_handle, dict):
        return None

    origin = action_handle.get("origin", "agent")
    if origin is None:
        origin = "agent"
    if not _is_exact_non_empty_str(origin):
        return None

    handle = _compact_action_handle({**action_handle, "origin": origin})
    kind = handle.get("kind")
    if not _is_exact_non_empty_str(handle.get("provider")):
        return None
    if kind == "email_message":
        if not _is_exact_non_empty_str(handle.get("message_id")) or not _is_exact_non_empty_str(
            handle.get("thread_id")
        ):
            return None
        return handle
    if kind == "slack_message":
        if not (
            _has_optional_exact_str(handle, "ts")
            and _has_optional_exact_str(handle, "thread_ts")
            and _has_optional_exact_str(handle, "scheduled_message_id")
        ):
            return None
        has_message_ts = "ts" in handle
        has_scheduled_id = "scheduled_message_id" in handle
        if not _is_exact_non_empty_str(handle.get("conversation_id")) or not (has_message_ts or has_scheduled_id):
            return None
        if has_message_ts and not isinstance(handle.get("thread_ts"), str):
            handle["thread_ts"] = handle["ts"]
        return handle

    return None


def _workflow_action_handles_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    handles: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for event in events:
        payload = event.get("content")
        if event.get("type") == "end" and isinstance(payload, dict):
            payload = payload.get("result")
        if not isinstance(payload, dict):
            continue
        handle = _workflow_action_handle_from_payload(payload)
        if not handle:
            continue
        signature = (
            handle.get("kind"),
            handle.get("provider"),
            handle.get("message_id"),
            handle.get("thread_id"),
            handle.get("conversation_id"),
            handle.get("ts"),
            handle.get("scheduled_message_id"),
        )
        if signature in seen:
            continue
        seen.add(signature)
        handles.append(handle)
    return handles


def _workflow_updated_context_from_events(
    *,
    events: list[dict[str, Any]],
    origin_metadata: dict[str, Any] | None,
    assistant_payload: dict[str, Any],
) -> dict[str, Any]:
    node_key = _workflow_node_key_from_origin_metadata(origin_metadata)
    if not node_key:
        return {}

    action_handles = _workflow_action_handles_from_events(events)
    assistant_message = assistant_payload.get("assistant_message")
    step_output: dict[str, Any] = {}

    if action_handles:
        step_output.update(action_handles[0])
        step_output["action"] = action_handles[0]
        step_output["actions"] = action_handles
    if isinstance(assistant_message, str) and assistant_message:
        if action_handles:
            step_output["assistant_message"] = assistant_message
        else:
            step_output["output"] = assistant_message

    if not step_output:
        return {}
    return {"steps": {node_key: step_output}}


async def _chat_response_payload(
    *,
    events: list[dict[str, Any]],
    conversation_id: str,
    message_id: str,
    root_call_id: str | None,
    run_status: str,
    error_info: dict[str, Any] | None,
    origin_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assistant_payload = await _agent_text_response_payload(conversation_id, root_call_id)
    response = {
        "success": True,
        "events": events,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "run_status": run_status,
        "error": error_info or None,
        **assistant_payload,
    }
    updated_context = _workflow_updated_context_from_events(
        events=events,
        origin_metadata=origin_metadata,
        assistant_payload=assistant_payload,
    )
    if updated_context:
        response["updatedContext"] = updated_context
    return response


def _no_run_row_replay_status(existing_part: ConversationPartData) -> tuple[str, bool]:
    """Status for a persisted user message that has no run row yet.

    Returns ``("running", True)`` while the part is young enough that the run
    row is plausibly still being created (the message is persisted before the
    run row), and ``("unknown", False)`` once it is older than
    ``NO_RUN_ROW_RUNNING_GRACE_SEC`` — at that age the absent run row means
    the turn crashed between message persistence and run creation, so reporting
    a non-running status lets the client recover/resubmit instead of replaying
    ``in_progress: true`` forever.
    """
    started_at = existing_part.started_at
    if started_at is None:
        return "unknown", False
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    age_sec = (datetime.now(timezone.utc) - started_at).total_seconds()
    if age_sec <= NO_RUN_ROW_RUNNING_GRACE_SEC:
        return "running", True
    return "unknown", False


async def _existing_chat_response_payload(conversation_id: str, message_id: str) -> dict[str, Any] | None:
    existing_part = await ConversationService.get_conversation_part(message_id)
    if existing_part is None or existing_part.conversation_id != conversation_id:
        return None

    runs = await ConversationService.list_runs(conversation_id, message_id=message_id, limit=1)
    run = runs[0] if runs else None
    if run is not None:
        run_status = run.status
        in_progress = run_status not in CONVERSATION_RUN_TERMINAL_STATUSES
        root_call_id = run.root_call_id
        error_info = run.error_info if run.error_info else None
    else:
        run_status, in_progress = _no_run_row_replay_status(existing_part)
        root_call_id = None
        error_info = None
    return {
        "success": True,
        "events": [],
        "conversation_id": conversation_id,
        "message_id": message_id,
        "already_processed": True,
        "in_progress": in_progress,
        "run_status": run_status,
        "error": error_info,
        **(await _agent_text_response_payload(conversation_id, root_call_id)),
    }


async def _active_conversation_run(conversation_id: str) -> Any | None:
    """Return the newest in-flight run on the conversation, or ``None``.

    ``list_runs`` returns newest-first, so the first in-flight row is the run
    a concurrent second submit must attach to or wait out.
    """
    runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
        limit=1,
    )
    return runs[0] if runs else None


async def _guard_conversation_turn_serialization(
    *,
    lifecycle: "_ExecutionLifecycle",
    current_user: Auth0User,
    conversation_id: str,
    lock_ttl_sec: int,
) -> None:
    """Reject a second concurrent turn on a conversation that already has one.

    The per-turn request lock keys on ``(conversation, message_id)``, so two
    sends with DIFFERENT message_ids to the same conversation would both pass
    it, both rebuild history without the other's turn, reserve interleaving
    seq blocks, and stream two assistant answers into one thread.

    Race reasoning. Two simultaneous submits could both query
    ``_active_conversation_run`` before either has created its run row and both
    see ``None``. To close that window we hold a conversation-scoped Redis lock
    (keyed on the conversation, independent of message_id) across the
    check-then-create span: only one submit acquires it, the other gets 409
    ``duplicate_in_flight`` here. The winner keeps the lock until its run row
    exists (released in the stream/non-stream paths right after run creation),
    after which the in-flight-run query — not the lock — gates further submits.
    The TTL is a backstop only; the explicit release covers the normal path so
    a fast-follow legitimate turn never waits it out.

    This guard is skipped for regenerate, which intentionally supersedes any
    in-flight run (it cancels them before cascading), and for brand-new
    conversations, which cannot yet have a concurrent turn.
    """
    acquired = await try_acquire_request_lock(
        tenant_id=current_user.tenant_name,
        conversation_id=conversation_id,
        message_id=_CONVERSATION_TURN_LOCK_MESSAGE,
        ttl_sec=lock_ttl_sec,
    )
    if not acquired:
        raise conflict_error(
            error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
            message=(
                "Another turn is being submitted on this conversation. Retry once it is accepted, "
                "or attach to the conversation stream."
            ),
            extra={"conversation_id": conversation_id},
        )
    lifecycle.conversation_turn_lock_lease = RequestLockLease(
        tenant_id=current_user.tenant_name,
        conversation_id=conversation_id,
        message_id=_CONVERSATION_TURN_LOCK_MESSAGE,
        owner_token=get_request_lock_owner_token(
            tenant_id=current_user.tenant_name,
            conversation_id=conversation_id,
            message_id=_CONVERSATION_TURN_LOCK_MESSAGE,
        ),
    )

    active_run = await _active_conversation_run(conversation_id)
    if active_run is not None:
        await lifecycle.release_conversation_turn_lock()
        raise conflict_error(
            error_code=ERROR_CODE_TURN_IN_FLIGHT,
            message=(
                "A turn is already in flight on this conversation. Attach to its recovery stream "
                "or cancel it before sending another message."
            ),
            extra={
                "conversation_id": conversation_id,
                "run_id": active_run.id,
                "root_call_id": active_run.root_call_id,
            },
        )


def _existing_chat_stream_event(existing_response: dict[str, Any]) -> dict[str, Any]:
    """Build a terminal SSE event for a retry of an already accepted chat turn."""
    conversation_id = existing_response["conversation_id"]
    message_id = existing_response["message_id"]
    content: dict[str, Any] = {
        "terminal": True,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "recovery_stream": f"/api/v1/conversations/{conversation_id}/stream",
        "already_processed": True,
        "in_progress": existing_response.get("in_progress", False),
        "run_status": existing_response.get("run_status"),
        "message": "Message has already been accepted. Use the conversation stream to recover the current state.",
    }
    for key in ("assistant_message", "assistant_part_id", "error"):
        if key in existing_response:
            content[key] = existing_response[key]
    return {
        "type": "stream_recovery",
        "content": content,
    }


async def _existing_chat_stream_events(existing_response: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    yield _existing_chat_stream_event(existing_response)


def _is_duplicate_user_message_error(exc: HTTPException) -> bool:
    """Identify the duplicate-part error emitted when a retry loses the DB insert race."""
    return (
        exc.status_code == 409
        and isinstance(exc.detail, dict)
        and exc.detail.get("error_code") == ERROR_CODE_ALREADY_PROCESSED
    )


async def _existing_chat_turn_response(
    *,
    existing_response: dict[str, Any],
    stream: bool,
    lock_lease: RequestLockLease | None,
) -> Any:
    # The turn already ran; free the dedup slot now so a fast-follow retry
    # replays the persisted turn instead of waiting out the TTL.
    if lock_lease is not None:
        await lock_lease.release()
    if stream:
        return create_sse_response(
            _existing_chat_stream_events(existing_response),
            cancel_on_disconnect=False,
        )
    return existing_response


def _resolve_checkpoint_window(
    agent: Any,
    conversation: Any,
) -> tuple[int | None, str | None]:
    """Check if a compatible memory checkpoint can window the parts query.

    Extracts the checkpoint from the conversation metadata directly
    (no additional DB call). Returns (min_seq, summary_text). If no
    usable checkpoint exists, both are None.
    """
    try:
        conv_metadata = getattr(conversation, "metadata", None) or {}
        raw = conv_metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
        if not isinstance(raw, dict) or not raw.get("summary_text"):
            return None, None

        agent_cfg = agent.config
        if (
            raw.get("max_conversation_messages") != agent_cfg.max_conversation_messages
            or raw.get("keep_messages") != agent_cfg.keep_messages
        ):
            return None, None

        covered_until_seq = raw.get("covered_until_seq")
        if not isinstance(covered_until_seq, int) or covered_until_seq <= 0:
            return None, None

        return covered_until_seq, raw["summary_text"]
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Checkpoint window check failed: {e}")
        return None, None


async def _rebuild_chat_history_for_request(
    *,
    request: BaseAgentRequest,
    agent: Any,
    conversation: ConversationData,
    conversation_id: str,
    is_new_conversation: bool,
    origin_type: str,
    current_user: Auth0User,
) -> tuple[Any, Any, tuple[str, str] | None, str | None]:
    """Rebuild history and handle regenerate-replaced-at cascades."""
    checkpoint_invalidated = False
    conversation_metadata = getattr(conversation, "metadata", None)
    if not isinstance(conversation_metadata, dict):
        conversation_metadata = {}
    regenerate_after_user_part_id = request.regenerate_after_user_part_id
    if regenerate_after_user_part_id:
        if is_new_conversation:
            raise HTTPException(
                status_code=404,
                detail="Cannot regenerate in a new conversation: the target user message does not exist.",
            )
        target_part = await ConversationService.get_conversation_part(regenerate_after_user_part_id)
        if target_part is None or target_part.conversation_id != conversation_id:
            raise HTTPException(
                status_code=404,
                detail=(f"Regenerate target part not found: {regenerate_after_user_part_id}"),
            )
        if target_part.part_type != "user":
            raise HTTPException(
                status_code=400,
                detail="Regenerate target must be a user message.",
            )
        if target_part.replaced_at is not None:
            raise HTTPException(
                status_code=409,
                detail="Regenerate target has already been replaced.",
            )

        # Flip the cancel token on any in-flight run for this conversation BEFORE
        # the cascade, so the prior turn stops streaming into rows being replaced.
        cancelled_root_call_ids = await cancel_active_runs_for_conversation(
            conversation_id,
            tenant=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
        )
        if cancelled_root_call_ids:
            logger.info(
                "Regenerate cancelled in-flight runs before cascade",
                data={
                    "conversation_id": conversation_id,
                    "cancelled_root_call_ids": cancelled_root_call_ids,
                },
            )

        replaced_count = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=target_part.seq,
        )
        logger.info(
            "Regenerate marked conversation parts replaced",
            data={
                "conversation_id": conversation_id,
                "from_seq": target_part.seq,
                "rows_replaced": replaced_count,
                "target_part_id": target_part.id,
            },
        )
        # The request lock keys on (conversation_id, message_id), so two regenerates
        # with different message_ids can run in parallel. The loser sees no rows
        # replaced and must bail before persisting under a superseded ancestor.
        if replaced_count == 0:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Regenerate target was concurrently replaced by another request; reload the conversation and retry."
                ),
            )

        checkpoint_raw = conversation_metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
        covered_until = checkpoint_raw.get("covered_until_seq") if isinstance(checkpoint_raw, dict) else None
        if isinstance(covered_until, int) and target_part.seq <= covered_until:
            await ConversationService.invalidate_memory_checkpoint(conversation_id)
            checkpoint_invalidated = True

    preloaded_last_response: tuple[str, str] | None = None
    conversation_origin_type = getattr(conversation, "origin_type", None) or origin_type
    # On the regenerate path, ``invalidate_memory_checkpoint`` may have just
    # rewritten metadata, and the cached response id may point at a replaced turn.
    if not regenerate_after_user_part_id:
        raw_state = conversation_metadata.get(ConversationService.LAST_RESPONSE_ID_METADATA_KEY)
        preloaded_last_response = ConversationService._deserialize_last_response_state(raw_state)

    if not is_new_conversation:
        from framework.agents.agent import Agent

        if checkpoint_invalidated:
            checkpoint_min_seq, summary_text = None, None
        else:
            checkpoint_min_seq, summary_text = _resolve_checkpoint_window(
                agent,
                conversation,
            )

        try:
            history, seq_map = await Agent._rebuild_llm_history_from_parts(
                conversation_id,
                parent_call_id=None,
                include_seq_map=True,
                min_seq=checkpoint_min_seq,
                user_timezone=request.client_timezone,
            )
            if summary_text and history is not None:
                summary_msg = {
                    "role": "user",
                    "content": conversation_summary_event(summary_text),
                }
                history.insert(0, summary_msg)
                if seq_map is not None:
                    seq_map.insert(0, None)
            return history, seq_map, preloaded_last_response, conversation_origin_type
        except ValueError as e:
            logger.warning(
                f"Skipping canonical history for conversation {conversation_id!r} due to integrity validation: {e}"
            )

    return [], None, preloaded_last_response, conversation_origin_type


async def _prepare_agent_chat_run(
    *,
    request: BaseAgentRequest,
    current_user: Auth0User,
    agent: Any,
    request_agent_id: str,
    agent_db_id: str,
    user_settings: dict[str, Any],
    allowed_kb_ids: Any,
    conversation: ConversationData,
    conversation_id: str,
    message_id: str,
    is_new_conversation: bool,
    origin_type: str,
    gather_label: str = "chat",
    kb_failure_label: str = "Knowledge base search",
    context_refs_failure_label: str = "Context reference resolution",
    log_label: str = "agent",
) -> ChatRunPreparation:
    """Gather turn context, build agent input, and persist the user message."""

    def timeout_label(name: str) -> str:
        return name if gather_label == "chat" else f"{gather_label} {name}"

    if not is_new_conversation and not request.regenerate_after_user_part_id:
        await _with_timeout(
            agent_chat_runtime.auto_skip_pending_question_requests(
                conversation_id=conversation_id,
                user_id=current_user.auth0_user_id,
            ),
            _GATHER_TIMEOUT_AUTO_SKIP_PENDING_QUESTIONS,
            None,
            timeout_label("auto_skip_pending_questions"),
        )

    defer_kb_search_until_history = bool(allowed_kb_ids and _effective_enable_query_rewrite(request))
    history_task = asyncio.create_task(
        _rebuild_chat_history_for_request(
            request=request,
            agent=agent,
            conversation=conversation,
            conversation_id=conversation_id,
            is_new_conversation=is_new_conversation,
            origin_type=origin_type,
            current_user=current_user,
        )
    )

    file_contents_task = asyncio.create_task(
        gather_authorized_attachment_contents(
            request.attachment_ids,
            current_user,
            include_vision_image=lambda attachment_metadata: _select_chat_vision_payload_inclusion(
                request,
                attachment_metadata,
            ),
        )
    )

    async def _image_contents_for_kb_search() -> list[dict[str, Any]] | None:
        """Image attachments for caption-first KB search.

        Only blocks on the attachment fetch when the turn actually carries
        attachments, so text-only turns keep their original timing and never
        couple KB search to attachment loading.
        """
        if not request.attachment_ids:
            return None
        return await asyncio.shield(file_contents_task)

    def _kb_search_timeout_outcome() -> KnowledgeSearchOutcome:
        # A KB-search timeout degrades retrieval just like a failure. Warn
        # whenever there were KBs to search, regardless of how they were
        # selected, so the model never confidently answers without retrieval.
        return KnowledgeSearchOutcome(
            None,
            [
                _context_loading_timeout_warning(
                    "knowledge_bases",
                    requested_count=len(allowed_kb_ids),
                )
            ]
            if allowed_kb_ids
            else [],
        )

    async def _kb_search_with_timeout(conversation_history_for_rewrite: list[dict[str, Any]] | None):
        # Caption image attachments into the search text before embedding so a
        # multimodal turn searches over its images, not just request.message.
        image_contents = await _image_contents_for_kb_search()
        return await _with_timeout(
            _search_knowledge_bases_best_effort(
                request,
                allowed_kb_ids,
                conversation_history_for_rewrite=conversation_history_for_rewrite,
                image_contents=image_contents,
                failure_label=kb_failure_label,
            ),
            _GATHER_TIMEOUT_KB_SEARCH,
            _kb_search_timeout_outcome(),
            timeout_label("kb_search"),
        )

    async def _search_kb_with_authorized_history():
        """Start KB search as soon as access-checked history is available."""
        conversation_history, _, _, _ = await asyncio.shield(history_task)
        return await _kb_search_with_timeout(_conversation_history_for_query_rewrite(conversation_history))

    kb_search_awaitable = (
        _search_kb_with_authorized_history() if defer_kb_search_until_history else _kb_search_with_timeout(None)
    )
    context_refs_task = asyncio.create_task(
        _with_timeout(
            _resolve_context_refs_best_effort(
                request.context_refs,
                failure_label=context_refs_failure_label,
            ),
            _GATHER_TIMEOUT_CONTEXT_REFS,
            ContextResolutionOutcome(
                [],
                [
                    _context_loading_timeout_warning(
                        "context_refs",
                        requested_count=len(request.context_refs) if isinstance(request.context_refs, list) else None,
                    )
                ]
                if request.context_refs
                else [],
            ),
            timeout_label("context_refs"),
        )
    )
    kb_search_task = asyncio.create_task(kb_search_awaitable)
    archival_recall_task = asyncio.create_task(
        recall_archival_for_memory_policy(
            memory_policy=request.memory_policy,
            user_id=current_user.auth0_user_id,
            message=request.message,
            agent_id=agent_db_id,
            timeout_sec=_GATHER_TIMEOUT_ARCHIVAL_RECALL,
            label=f"{gather_label} archival_recall",
        )
    )
    conversation_recall_task = asyncio.create_task(
        recall_conversations_for_memory_policy(
            memory_policy=request.memory_policy,
            user_id=current_user.auth0_user_id,
            agent_id=agent_db_id,
            query=request.message,
            timeout_sec=_GATHER_TIMEOUT_CONVERSATION_RECALL,
            label=f"{gather_label} conversation_recall",
        )
    )
    user_profile_task = asyncio.create_task(
        _with_timeout(_fetch_user_profile(), _GATHER_TIMEOUT_USER_PROFILE, {}, timeout_label("user_profile"))
    )
    pre_llm_tasks = [
        history_task,
        file_contents_task,
        context_refs_task,
        kb_search_task,
        archival_recall_task,
        conversation_recall_task,
        user_profile_task,
    ]
    all_db_prompt_blocks_task = asyncio.create_task(
        _with_timeout_tracked(
            load_db_prompt_blocks(None, include_disabled=True, include_all_dynamic_overrides=False),
            _GATHER_TIMEOUT_CONTEXT_BLOCKS,
            [],
            timeout_label("prompt_block_rows"),
        )
    )
    prompt_configs_task = asyncio.create_task(
        _with_timeout_tracked(
            _load_prompt_configs(current_user.auth0_user_id),
            _GATHER_TIMEOUT_PROMPT_CONFIGS,
            {},
            "prompt_configs",
        )
    )

    async def _build_prompt_block_sources_after_dependencies() -> tuple[
        tuple[Any, list[dict[str, Any]]], list[tuple[Any, str, Any]]
    ]:
        prompt_configs_outcome, all_db_prompt_blocks_outcome = await asyncio.gather(
            prompt_configs_task, all_db_prompt_blocks_task
        )
        return await _build_prompt_block_sources_for_agent_and_children(
            agent,
            prompt_configs=prompt_configs_outcome.value,
            preload_only=False,
            label=timeout_label("prompt_blocks"),
            db_prompt_blocks=all_db_prompt_blocks_outcome.value,
        )

    prompt_blocks_task = asyncio.create_task(_build_prompt_block_sources_after_dependencies())
    (
        conv_history_result,
        file_contents,
        context_resolution,
        kb_search,
        archival_recall_results,
        conversation_recall_matches,
        user_profile,
        prompt_configs_outcome,
        all_db_prompt_blocks_outcome,
        prompt_block_sources,
    ) = await _gather_or_cancel(
        [
            *pre_llm_tasks,
            prompt_configs_task,
            all_db_prompt_blocks_task,
            prompt_blocks_task,
        ]
    )
    prompt_configs = prompt_configs_outcome.value
    all_db_prompt_blocks = all_db_prompt_blocks_outcome.value
    prompt_config = _prompt_config_for_agent(prompt_configs, agent)

    (
        conversation_history,
        conversation_history_seq_map,
        preloaded_last_response,
        conversation_origin_type,
    ) = conv_history_result  # type: ignore[misc]
    should_auto_title = _should_auto_title(conversation_origin_type)
    schedule_memory = not _resolve_automated_turn(request, conversation_origin_type)
    root_prompt_block_sources, child_prompt_block_sources = prompt_block_sources  # type: ignore[misc]
    context_blocks_snapshot, db_prompt_blocks = root_prompt_block_sources
    all_entities = context_resolution.entities
    kb_results = kb_search.results
    # The root agent's registered-block snapshot is ``None`` only when the
    # build timed out or raised (a successful build always returns a dict,
    # possibly empty). Treat that — and a degraded prompt-config / db-block
    # load that feeds it — as silent system-prompt degradation worth warning
    # the model about, so it doesn't answer as if its full instructions loaded.
    context_loading_warnings = [*context_resolution.warnings, *kb_search.warnings]
    if context_blocks_snapshot is None or all_db_prompt_blocks_outcome.degraded:
        context_loading_warnings.append(
            ContextLoadingWarning(
                source="system_prompt",
                code="prompt_blocks_degraded",
                message="Part of the agent's configured system prompt could not be loaded for this turn.",
            )
        )
    if prompt_configs_outcome.degraded:
        context_loading_warnings.append(
            ContextLoadingWarning(
                source="system_prompt",
                code="prompt_config_degraded",
                message="The agent's prompt configuration could not be loaded for this turn.",
            )
        )
    context_snapshot_map = build_context_snapshot_map(
        agent,
        request_agent_id,
        context_blocks_snapshot,
        registered_agent_snapshots=child_prompt_block_sources,
    )

    if request.attachment_ids and not file_contents:
        raise HTTPException(status_code=400, detail="No valid attachments found")

    llm_input, enrichment_data, has_images = _prepare_enriched_llm_input(
        request,
        kb_results=kb_results,
        file_contents=file_contents,
        all_entities=all_entities,
    )

    if request.memory_policy is not None and conversation_recall_matches:
        conversation_recall_body = await format_conversation_recall_best_effort(
            conversation_recall_matches,
            max_total_chars=request.memory_policy.conversation_max_chars,
            max_matches=request.memory_policy.conversation_limit,
            timeout_sec=_FORMAT_TIMEOUT_CONVERSATION_RECALL,
            label=f"{gather_label} format_conversation_recall",
        )
    else:
        conversation_recall_body = None

    memory_reminder_blocks: list[str] = []
    enrichment_data = _inject_memory_reminders(
        archival_recall_results,
        conversation_recall_body,
        memory_reminder_blocks,
        enrichment_data,
    )
    context_warning_block = _context_loading_warning_block(context_loading_warnings)
    if context_warning_block is not None:
        memory_reminder_blocks.append(context_warning_block)
        enrichment_data = enrichment_data or {}
        enrichment_data["context_warnings"] = [warning.as_payload() for warning in context_loading_warnings]

    agent_input = build_user_content(
        enriched_text=llm_input,
        file_contents=file_contents,
        model=request.model,
        image_detail=request.image_detail,
        has_images=has_images,
    )
    request_context = _build_request_context(
        current_user=current_user,
        agent_name=agent.name,
        user_settings=user_settings,
        client_timezone=request.client_timezone,
        user_profile=user_profile,
        prompt_configs=prompt_configs,
        session_context=request.session_context,
    )
    request_context.knowledge_bases = list(allowed_kb_ids) if allowed_kb_ids is not None else None
    request_context.skills = list(request.skills) if request.skills is not None else None
    request_context.artifacts = list(request.artifacts) if request.artifacts is not None else None
    response_preference_overrides = {
        field: value
        for field in ("voice", "style", "verbosity")
        if (value := getattr(request, field, None)) is not None
    }
    if response_preference_overrides:
        request_context.set_agent_response_preferences(response_preference_overrides)
    if request.memory_policy:
        request_context.set_memory_policy(request.memory_policy.model_dump())
    prompt_block_overrides = registered_prompt_block_overrides(all_db_prompt_blocks)
    if prompt_block_overrides:
        request_context.set_prompt_block_overrides(prompt_block_overrides)

    prompt_block_payloads = runtime_db_prompt_blocks(db_prompt_blocks)
    if request.prompt_blocks:
        prompt_block_payloads.extend(
            await prompt_block_payloads_for_principal(request.prompt_blocks, current_principal=current_user)
        )
    runtime_prompt_groups = route_prompt_blocks(prompt_block_payloads)
    registered_prompt_groups = route_configured_registered_prompt_blocks(
        context_blocks_snapshot,
        agent_name=agent.name,
        prompt_config=prompt_config if isinstance(prompt_config, dict) else None,
        prompt_block_overrides=prompt_block_overrides,
    )
    add_system_blocks_to_request_context(request_context, runtime_prompt_groups.sorted_system())
    add_user_blocks_to_request_context(
        request_context,
        prefixes=runtime_prompt_groups.sorted_user_prefixes(),
        reminders=[*runtime_prompt_groups.sorted_user_reminders(), *memory_reminder_blocks],
    )
    persisted_turn_input = _build_persisted_turn_input(
        agent_input,
        request_context=request_context,
        runtime_prompt_groups=runtime_prompt_groups,
        registered_prompt_groups=registered_prompt_groups,
        reminder_blocks=memory_reminder_blocks,
    )
    # Snapshot for the _prepare_request_context cache.
    # None = timed out / failed (mixin skips rebuild); {} = no blocks configured.
    request_context.set_db_prompt_block_rows(all_db_prompt_blocks)
    request_context.set_context_snapshots(context_snapshot_map)

    initial_seq = await _reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        message_id=message_id,
        content=request.message,
        log_label=log_label,
        enrichment_data=enrichment_data,
        turn_input=persisted_turn_input,
        attachment_ids=request.attachment_ids,
    )
    return ChatRunPreparation(
        agent_input=agent_input,
        request_context=request_context,
        conversation_history=conversation_history,
        conversation_history_seq_map=conversation_history_seq_map,
        preloaded_last_response=preloaded_last_response,
        should_auto_title=should_auto_title,
        schedule_memory=schedule_memory,
        initial_seq=initial_seq,
    )


async def _persist_error_assistant_message(
    conversation_id: str,
    error_type: str,
    error_message: str,
    error_info: dict[str, Any] | None = None,
) -> None:
    """Persist an error assistant message so it survives page refresh."""
    safe_error_type = redact_text(error_type, max_chars=256)
    safe_error_message = redact_text(error_message)
    classified_error_info = error_info or enrich_error_info(
        {
            "error_type": safe_error_type,
            "error_message": safe_error_message,
        }
    )
    try:
        error_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        await ExecutionService.record_agent_text_segment(
            conversation_id=conversation_id,
            call_id=f"err_{uuid.uuid4().hex[:12]}",
            parent_call_id=None,
            root_call_id=None,
            content="**Error**: Agent run failed.",
            seq=error_seq,
            extra_metadata={
                "is_error": True,
                "error_type": safe_error_type,
                "error_message": safe_error_message,
                "error_info": classified_error_info,
                **classification_from_error_info(classified_error_info),
            },
        )
    except Exception as e:  # noqa: BLE001 — must not mask original endpoint failure
        logger.error(f"Failed to persist error for conversation_id={conversation_id}: {e}")


def _http_exception_message(http_exc: HTTPException) -> str:
    if http_exc.detail is None:
        return str(http_exc)
    return str(http_exc.detail)


def _history_budget_error_detail(exc: HistoryBudgetExceeded) -> str:
    return (
        f"Context too large to recover: most recent message is "
        f"{exc.message_tokens} tokens, exceeds the model's per-message "
        f"budget of {exc.budget_tokens}."
    )


def _error_info(exc: Exception, request_id: str | None) -> dict[str, Any]:
    """Build an enriched error-info payload for any handled exception type.

    Dispatch on the exception class so the status-code and message
    derivation that each variant needs lives in one place: ``HTTPException``
    pins its own status code, ``HistoryBudgetExceeded`` surfaces as a 413
    with a recoverable-context message, and any other exception falls back
    to its redacted type/message.
    """
    if isinstance(exc, HTTPException):
        return enrich_error_info(
            {
                "error_type": redact_text(type(exc).__name__, max_chars=256),
                "error_message": redact_text(_http_exception_message(exc)),
            },
            exc=exc,
            status_code=exc.status_code,
            request_id=request_id,
            prefer_status_code=True,
        )
    if isinstance(exc, HistoryBudgetExceeded):
        return enrich_error_info(
            {"error_type": "HistoryBudgetExceeded", "error_message": _history_budget_error_detail(exc)},
            exc=exc,
            status_code=413,
            request_id=request_id,
        )
    return enrich_error_info(
        {
            "error_type": redact_text(type(exc).__name__, max_chars=256),
            "error_message": redact_text(str(exc)),
        },
        exc=exc,
        request_id=request_id,
    )


@dataclass
class _ExecutionLifecycle:
    tenant_name: str
    handed_off: bool = False
    lock_lease: RequestLockLease | None = None
    # Conversation-turn serialization lock (item: per-conversation turn
    # serialization). Keyed on the conversation, NOT the message_id, so two
    # concurrent submits with different message_ids to the same conversation
    # cannot both pass the in-flight-run check. Held only until the run row
    # exists — once it does, the in-flight-run query gates later submits — so
    # it is released eagerly after run creation, not at request end.
    conversation_turn_lock_lease: RequestLockLease | None = None
    run_id: str | None = None
    run_finalized: bool = False
    sse_lease: SseSlotLease | None = None
    runtime_call_id: str | None = None

    def hand_off(self) -> None:
        self.handed_off = True
        if self.sse_lease is not None:
            self.sse_lease.handed_off = True

    def release_sse_slot(self) -> None:
        if self.sse_lease is not None:
            self.sse_lease.release_if_unhanded()
            if self.sse_lease.released:
                self.sse_lease = None

    async def release_conversation_turn_lock(self) -> None:
        """Drop the conversation-turn lock once the run row exists (or on failure).

        Idempotent and unconditional: the conversation-turn lock guards only
        the check-then-create window. It must be freed regardless of
        ``handed_off`` (the streaming path hands off the per-turn lock to the
        detached task but still needs the conversation lock gone as soon as the
        run row lands) and even on error before run creation, otherwise the next
        legitimate turn waits out the TTL.
        """
        if self.conversation_turn_lock_lease is None:
            return
        lease = self.conversation_turn_lock_lease
        self.conversation_turn_lock_lease = None
        try:
            await lease.release()
        except Exception as exc:  # noqa: BLE001 — cleanup must never mask the turn outcome
            logger.warning(f"Failed to release conversation-turn lock for {lease.conversation_id}: {exc}")

    async def release_lock_if_unhanded(self) -> None:
        await self.release_conversation_turn_lock()
        # After handoff the detached consumer / shielded task owns the lease
        # and releases it once execution finishes — releasing here would free
        # the dedup slot out from under the still-running turn.
        if self.lock_lease is not None and not self.handed_off:
            await self.lock_lease.release()

    async def fail(self, *, status: str, error_info: dict[str, Any] | None = None) -> None:
        self.release_sse_slot()
        if not self.handed_off and self.run_id and not self.run_finalized:
            await agent_chat_runtime.finish_conversation_run_best_effort(
                run_id=self.run_id,
                status=status,
                error_info=error_info,
            )
            self.run_finalized = True


async def _acquire_request_lock_and_slot(
    *,
    current_user: Auth0User,
    stream: bool,
    lock_conversation_id: str | None,
    lock_message_id: str | None,
    lock_ttl_sec: int,
    duplicate_detail: str,
    duplicate_error_code: str | None = None,
) -> _ExecutionLifecycle:
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    if lock_conversation_id is not None and lock_message_id is not None:
        acquired = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=lock_conversation_id,
            message_id=lock_message_id,
            ttl_sec=lock_ttl_sec,
        )
        if not acquired:
            if duplicate_error_code is not None:
                raise conflict_error(error_code=duplicate_error_code, message=duplicate_detail)
            raise HTTPException(status_code=409, detail=duplicate_detail)
        lifecycle.lock_lease = RequestLockLease(
            tenant_id=current_user.tenant_name,
            conversation_id=lock_conversation_id,
            message_id=lock_message_id,
            owner_token=get_request_lock_owner_token(
                tenant_id=current_user.tenant_name,
                conversation_id=lock_conversation_id,
                message_id=lock_message_id,
            ),
        )

    try:
        if stream:
            lifecycle.sse_lease = await acquire_sse_slot_or_503(
                tenant_id=current_user.tenant_name,
                user_id=current_user.auth0_user_id,
                acquire=try_acquire_sse_slot,
                release=release_sse_slot,
            )
    except BaseException:
        await lifecycle.release_lock_if_unhanded()
        raise
    return lifecycle


def _require_stream_conversation_run(run_id: str | None, *, surface: str) -> str:
    if isinstance(run_id, str) and run_id:
        return run_id
    raise HTTPException(
        status_code=503,
        detail=f"{surface} streaming is temporarily unavailable because conversation run tracking could not start.",
    )


async def _finish_conversation_run_from_events(
    *,
    events: list[Any],
    conversation_id: str,
    user_id: str,
    run_id: str | None,
    root_call_id: str,
) -> tuple[str, dict[str, Any] | None]:
    for event in events:
        await agent_chat_runtime.record_conversation_run_event_markers(
            event=event,
            conversation_id=conversation_id,
            user_id=user_id,
            run_id=run_id,
        )
    final_status, error_info = agent_chat_runtime.derive_run_status_from_events(events, root_call_id=root_call_id)
    await agent_chat_runtime.finish_conversation_run_best_effort(
        run_id=run_id,
        status=final_status,
        error_info=error_info,
    )
    return final_status, error_info


async def _execute_non_stream_run(
    *,
    event_generator: Any,
    conversation_id: str,
    message_id: str,
    user_id: str,
    tenant_name: str,
    agent_id: str | None,
    root_call_id: str,
    run_id: str | None,
    schedule_memory: bool,
    lock_lease: RequestLockLease | None,
    persist_error_on_failure: bool,
    cancelled_message: str,
    build_response: Callable[[list[Any], str, dict[str, Any] | None], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Consume a non-stream agent run and finalize its durable state.

    Runs in a dedicated task that the request handler awaits behind
    ``asyncio.shield``, so a client disconnect (e.g. the caller's HTTP
    timeout) cancels only the request handler — the run completes and
    persists server-side, and a retry with the same ``message_id`` replays
    the terminal payload via the dedup path. Explicit cancellation is
    unaffected: the cancel endpoints flip the run's cooperative cancellation
    token, which surfaces as a root ``OperationCancelled`` error event and
    derives a ``cancelled`` run status here. Because the request handler may
    be gone before the run finishes, this task owns all execution-phase
    cleanup (run finalization, dedup lock release, error persistence); the
    handler's exception clauses skip those steps once execution is handed
    off to this task.

    ``build_response`` shapes the surface-specific success payload from the
    collected events / derived run status; ``persist_error_on_failure``
    controls whether a failed run writes an error assistant message (chat and
    direct sub-agent do; direct tool surfaces failure via its execution part).
    """
    run_finalized = False
    try:
        # Heartbeat the run row while the agent executes: a shielded run can
        # outlive the staleness threshold, and without the heartbeat
        # stale-run recovery would fail it mid-flight.
        async with agent_chat_runtime.conversation_run_freshness(run_id):
            # Production non-stream responses fail closed; capture mode is only for explicit diagnostics.
            events = await collect_events_to_json(event_generator, collection_error_policy="raise")
        final_status, error_info = await _finish_conversation_run_from_events(
            events=events,
            conversation_id=conversation_id,
            user_id=user_id,
            run_id=run_id,
            root_call_id=root_call_id,
        )
        run_finalized = True
        # Mirror the detached streaming path: only schedule sleep-time
        # memory processing on a successful run. Failed/errored runs
        # leave the memory tier untouched so a partial or broken turn
        # doesn't seed misleading recollections.
        if final_status == "completed" and schedule_memory:
            schedule_memory_creation(
                conversation_id,
                user_id,
                tenant_name,
                agent_id=agent_id,
            )
        return await build_response(events, final_status, error_info)
    except (asyncio.CancelledError, Exception) as exc:
        if run_finalized:
            # The run already finalized to its durable terminal status (the
            # run row reflects the true outcome) before this failure — it can
            # only have come from response shaping (``build_response``'s DB
            # read). Surfacing it as a failed turn here would corrupt a
            # conversation that actually succeeded: it would overwrite the
            # finalized status and persist a spurious is_error part onto a
            # completed turn. Re-raise so the caller still sees the error,
            # but leave the finalized run/conversation state untouched.
            raise
        if isinstance(exc, asyncio.CancelledError):
            status = "cancelled"
            cleanup_error_info: dict[str, Any] = {
                "error_type": "CancelledError",
                "error_message": cancelled_message,
            }
        else:
            status = "failed"
            cleanup_error_info = _error_info(exc, root_call_id)
        await agent_chat_runtime.finish_conversation_run_best_effort(
            run_id=run_id,
            status=status,
            error_info=cleanup_error_info,
        )
        if status == "failed" and persist_error_on_failure:
            await _persist_error_assistant_message(
                conversation_id,
                error_type=cleanup_error_info["error_type"],
                error_message=cleanup_error_info["error_message"],
                error_info=cleanup_error_info,
            )
        raise
    finally:
        # LLM work is done; release the dedup lock eagerly so fast-follow
        # retries replay the persisted turn instead of waiting out the TTL.
        if lock_lease is not None:
            try:
                await lock_lease.release()
            except Exception as release_exc:  # noqa: BLE001 — cleanup must not mask the run outcome
                logger.warning(f"Failed to release request lock for non-stream chat {conversation_id}: {release_exc}")


class _DetachedRunIdleWatchdog:
    """Governs a detached run via inactivity and a wall-clock hard ceiling.

    A chat run is consumed in a background task so its answer persists for
    reconnect even after the originating browser SSE closes (the relay is
    created with ``cancel_on_disconnect=False``). A detached run (no SSE
    subscriber: neither the originating relay nor a recovery-stream
    reconnect) must keep running for as long as it is doing useful work —
    long autonomous jobs must not be killed merely for being long while the
    user is away — but an *abandoned* run that is no longer making progress,
    or one stuck in a runaway loop, must not bill tokens forever.

    Cross-worker shared state:

    * Both governance inputs — subscriber presence and last-progress time —
      live in Redis keyed by ``root_call_id`` (see
      ``framework.utils.detached_run_state``), so a run consumed on worker A
      is governed correctly when a recovery-stream reconnect on worker B is
      watching it, and progress observed only on the consuming worker is
      visible to the poll wherever it runs. Without Redis the state degrades
      to per-process (single-worker correct, best-effort otherwise), matching
      the request-dedup and SSE-slot patterns.

    Progress signal:

    * "Progress" is the run being actively worked. The consume loop stamps
      progress (a) per emitted event and (b) on a coarse heartbeat while any
      tool call is in flight (between its ``START`` and ``END``), so a single
      long-running tool that emits no events for longer than the idle window
      is not mistaken for an abandoned run. The watchdog only *reads* the
      stamp on a coarse poll.

    Inactivity:

    * The poll reads the cross-worker subscriber count each tick. While any
      subscriber is attached (this worker's relay or a recovery stream on any
      worker) the run is being watched and is never idle-cancelled. Once the
      count reaches zero the run is detached, and the poll cancels the
      still-active run after it has made no progress for
      ``DETACHED_RUN_IDLE_CANCEL_SECONDS`` continuous seconds. A detached run
      that keeps making progress survives indefinitely under this check.
    * Registration stamps the initial progress mark, covering the "never
      attached, never emitted" case.

    Hard ceiling (independent backstop, always armed):

    * ``DETACHED_RUN_HARD_CEILING_SECONDS`` is a conservative wall-clock
      safety net against an abandoned-but-still-emitting runaway (e.g. an
      infinite tool loop), NOT a normal-operation limit — its default is
      generous. Independent of subscriber state and of the inactivity timer:
      even an actively-emitting detached run is cancelled once wall-clock
      since run start exceeds the ceiling.

    Both checks cancel only a still-active run (``is_call_active``) via the
    same ``cancel_call`` path the explicit cancel endpoint uses — the run's
    existing detached consumer turns the flipped token into the normal
    terminal/cancellation event and durable finalization.

    The watchdog is owned by ``_consume_detached_chat_stream``: registered
    when consumption starts and force-removed in its ``finally``, so a run
    that finishes (normally or cancelled) never leaves a dangling task —
    neither the inactivity poll nor the ceiling task — and its Redis state is
    cleared.
    """

    _POLL_DIVISOR = 4
    _MIN_POLL_SECONDS = 0.01
    _MAX_POLL_SECONDS = 15.0

    def __init__(self, root_call_id: str, idle_seconds: float, hard_ceiling_seconds: float) -> None:
        self._root_call_id = root_call_id
        self._idle_seconds = idle_seconds
        self._hard_ceiling_seconds = hard_ceiling_seconds
        self._idle_task: asyncio.Task[None] | None = None
        self._ceiling_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._finished = False

    async def arm(self) -> None:
        """Stamp the initial progress mark and start the poll and hard ceiling.

        Called once at registration (no subscriber yet); the registration
        time is the initial progress mark, covering the "never attached,
        never emitted" case. The poll stays armed for the run's lifetime and
        reads the cross-worker subscriber count each tick, so an attach on
        any worker keeps the run alive without disarming a local task.
        """
        async with self._lock:
            if self._finished:
                return
            await detached_run_state.note_progress(self._root_call_id)
            if self._idle_task is None:
                self._idle_task = asyncio.create_task(self._inactivity_poll())
            if self._ceiling_task is None:
                self._ceiling_task = asyncio.create_task(self._hard_ceiling())

    async def finish(self) -> None:
        """Stop governing: the run reached a terminal state on its own."""
        async with self._lock:
            self._finished = True
            idle = self._idle_task
            self._idle_task = None
            ceiling = self._ceiling_task
            self._ceiling_task = None
            await self._cancel_task(idle)
            await self._cancel_task(ceiling)

    @staticmethod
    async def _cancel_task(task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def _poll_interval(self) -> float:
        return min(
            self._MAX_POLL_SECONDS,
            max(self._MIN_POLL_SECONDS, self._idle_seconds / self._POLL_DIVISOR),
        )

    async def _cancel_active(self, reason: str) -> bool:
        """Cancel the run if its runtime call is active. Returns active-ness.

        ``False`` means there was no active call to cancel — the run is
        either not yet active (still in the detached prep phase before
        ``agent.run``) or already terminal. The inactivity poll uses this to
        avoid burning out on a pre-active run.
        """
        if not await is_call_active(self._root_call_id):
            return False
        # ``cancel_call`` with no owner is the admin/internal wildcard — the
        # same owner-bypass the SSE-disconnect path uses to cancel its own
        # stream without re-resolving the run owner. The run's existing
        # detached consumer turns the flipped token into the normal
        # terminal/cancellation event and durable finalization.
        cancelled = await cancel_call(self._root_call_id)
        if cancelled:
            logger.info(f"Cancelled detached run {self._root_call_id}: {reason}")
        else:
            logger.info(
                f"Detached-run governance for {self._root_call_id} found no active call to cancel "
                f"({reason}); run likely already completed"
            )
        return True

    async def _inactivity_poll(self) -> None:
        try:
            interval = self._poll_interval()
            while True:
                await asyncio.sleep(interval)
                if await detached_run_state.subscriber_count(self._root_call_id) > 0:
                    # A subscriber on this or another worker is watching the
                    # run: it is not abandoned, so the inactivity check does
                    # not apply this tick. The hard ceiling still governs it.
                    continue
                idle_for = await detached_run_state.seconds_since_progress(self._root_call_id)
                if idle_for is not None and idle_for >= self._idle_seconds:
                    if await self._cancel_active(
                        f"no progress for {idle_for:.0f}s while detached (idle window {self._idle_seconds:.0f}s)"
                    ):
                        return
                    # No active call yet: the run is still in its detached prep
                    # phase before ``agent.run`` arms the runtime call (a prep
                    # gather + DB stalls can exceed the idle window). Refresh
                    # the progress mark and keep polling so the run gets a full
                    # idle window once it actually starts, instead of leaving
                    # it governed only by the hard ceiling.
                    await detached_run_state.note_progress(self._root_call_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — last line of a detached task: log loudly, never leak
            logger.exception(f"Inactivity poll for detached run {self._root_call_id} failed")

    async def _hard_ceiling(self) -> None:
        try:
            await asyncio.sleep(self._hard_ceiling_seconds)
            await self._cancel_active(
                f"exceeded detached-run hard ceiling of {self._hard_ceiling_seconds:.0f}s wall-clock"
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — last line of a detached task: log loudly, never leak
            logger.exception(f"Hard-ceiling watchdog for detached run {self._root_call_id} failed")


# Active idle watchdogs keyed by ``root_call_id``. These hold the per-worker
# asyncio poll/ceiling tasks for runs consumed on THIS worker; the governance
# state they read (subscriber presence, last-progress time) is shared across
# workers via ``framework.utils.detached_run_state``. A run consumed on
# another worker has no entry here, but its subscriber/progress state is still
# visible to that worker's poll.
_DETACHED_RUN_IDLE_WATCHDOGS: dict[str, _DetachedRunIdleWatchdog] = {}
_DETACHED_RUN_IDLE_WATCHDOGS_LOCK = asyncio.Lock()


async def _register_detached_run_watchdog(root_call_id: str) -> _DetachedRunIdleWatchdog:
    """Create the idle watchdog for a detached run before consumption starts."""
    watchdog = _DetachedRunIdleWatchdog(
        root_call_id,
        settings.DETACHED_RUN_IDLE_CANCEL_SECONDS,
        settings.DETACHED_RUN_HARD_CEILING_SECONDS,
    )
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        _DETACHED_RUN_IDLE_WATCHDOGS[root_call_id] = watchdog
    await watchdog.arm()
    return watchdog


async def _finish_detached_run_watchdog(root_call_id: str) -> None:
    """Remove and disarm the idle watchdog when a detached run terminates."""
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        watchdog = _DETACHED_RUN_IDLE_WATCHDOGS.pop(root_call_id, None)
    if watchdog is not None:
        await watchdog.finish()
    await detached_run_state.clear_run_state(root_call_id)


async def detached_run_subscriber_attached(root_call_id: str) -> str:
    """Record a subscriber for a detached run; return its detach token.

    Works regardless of which worker consumes the run: presence is recorded
    in the shared store, so a recovery stream on a worker without the
    consuming watchdog still keeps the run alive. The returned token must be
    passed to :func:`detached_run_subscriber_detached`; only that exact token
    is removed, so a detach that never attached cannot corrupt the count.
    """
    return await detached_run_state.attach_subscriber(root_call_id)


async def detached_run_subscriber_detached(root_call_id: str, token: str) -> None:
    """Remove a subscriber recorded by :func:`detached_run_subscriber_attached`."""
    await detached_run_state.detach_subscriber(root_call_id, token)


async def detached_run_subscriber_refresh(root_call_id: str, token: str) -> None:
    """Re-anchor a still-connected subscriber so a long watch is not TTL-evicted."""
    await detached_run_state.refresh_subscriber(root_call_id, token)


async def detached_run_note_progress(root_call_id: str) -> None:
    """Stamp run progress in the shared store (per event and tool heartbeat)."""
    await detached_run_state.note_progress(root_call_id)


class _DetachedSseRelay:
    """Best-effort single-subscriber relay for events from a background run.

    The background run must never wait on browser delivery. If the subscriber
    disconnects or falls behind the bounded queue, the relay detaches and the
    run continues without live event delivery.
    """

    _DONE = object()

    def __init__(
        self,
        *,
        max_queue_size: int = 512,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)
        self._subscriber_attached = True
        self._closed = False
        self._root_call_id = root_call_id
        self._conversation_id = conversation_id

    async def publish(self, event: Any) -> None:
        """Publish an event while the SSE subscriber is still attached."""
        if not self._subscriber_attached or self._closed:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._close(
                terminal_event=self._stream_detached_event("subscriber_overrun"),
                discard_queued=True,
            )

    async def finish(self) -> None:
        """Signal stream completion if the subscriber is still attached."""
        self._close()

    async def stream(self):
        """Yield events to SSE without owning the background execution.

        Entering this generator is the originating request's SSE subscriber
        attaching; its ``finally`` is that subscriber detaching. Reporting
        presence here (not at construction) keeps the attach/detach signal in
        an async context and race-free with watchdog registration, which the
        spawn site performs before this generator is consumed.
        """
        subscriber_token: str | None = None
        try:
            if self._root_call_id is not None:
                try:
                    subscriber_token = await detached_run_subscriber_attached(self._root_call_id)
                except Exception as exc:  # noqa: BLE001 - relay delivery can continue without watchdog presence.
                    logger.warning(f"Detached SSE relay subscriber attach failed for {self._root_call_id}: {exc}")
            while True:
                if self._closed and self._queue.empty():
                    return
                item = await self._queue.get()
                if item is self._DONE:
                    return
                yield item
        finally:
            # Detach only the token this generator actually attached: an attach
            # that raised leaves ``subscriber_token`` None, so a failed attach
            # never decrements another subscriber's presence.
            if self._root_call_id is not None and subscriber_token is not None:
                try:
                    await detached_run_subscriber_detached(self._root_call_id, subscriber_token)
                except Exception as exc:  # noqa: BLE001 - close must still run after watchdog cleanup failure.
                    logger.warning(f"Detached SSE relay subscriber detach failed for {self._root_call_id}: {exc}")
            self._close()

    def _stream_detached_event(self, reason: str) -> dict[str, Any]:
        recovery_stream = f"/api/v1/conversations/{self._conversation_id}/stream" if self._conversation_id else None
        return {
            "type": "stream_detached",
            "call_id": self._root_call_id,
            "root_call_id": self._root_call_id,
            "content": {
                "terminal": True,
                "reason": reason,
                "conversation_id": self._conversation_id,
                "recovery_stream": recovery_stream,
                "message": "Live event delivery detached because the subscriber fell behind.",
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def _close(self, terminal_event: Any | None = None, *, discard_queued: bool = False) -> None:
        self._subscriber_attached = False
        if self._closed:
            return
        self._closed = True
        if discard_queued:
            while not self._queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._queue.get_nowait()
        if terminal_event is not None:
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(terminal_event)
        if self._queue.empty():
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(self._DONE)


def _detached_stream_error_payload(root_call_id: str, error_info: dict[str, Any]) -> dict[str, Any]:
    safe_error_info = redact_value(error_info)
    classification = classification_from_error_info(safe_error_info) if isinstance(safe_error_info, dict) else {}
    return {
        "type": "error",
        "call_id": root_call_id,
        "root_call_id": root_call_id,
        "content": {
            "error_type": safe_error_info.get("error_type", "ExecutionError")
            if isinstance(safe_error_info, dict)
            else "ExecutionError",
            "error_message": safe_error_info.get("error_message", "Execution failed")
            if isinstance(safe_error_info, dict)
            else "Execution failed",
            **classification,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _stream_accepted_event(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    conversation_run_id: str | None,
) -> dict[str, Any]:
    content: dict[str, Any] = {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "recovery_stream": f"/api/v1/conversations/{conversation_id}/stream",
    }
    if conversation_run_id is not None:
        content["conversation_run_id"] = conversation_run_id
    return {
        "type": "stream_accepted",
        "call_id": root_call_id,
        "root_call_id": root_call_id,
        "content": content,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _stream_run_started_event(
    *,
    conversation_id: str,
    root_call_id: str,
    conversation_run_id: str,
) -> dict[str, Any]:
    """Follow-up to ``stream_accepted`` carrying the conversation run id.

    The preflight detached path publishes ``stream_accepted`` before the run
    row exists, so its ``conversation_run_id`` is null. Once
    ``start_conversation_run`` returns in the background task this event
    relays the id so the client can correlate the stream to
    ``/cancel/run/{run_id}``.
    """
    return {
        "type": "stream_run_started",
        "call_id": root_call_id,
        "root_call_id": root_call_id,
        "content": {
            "conversation_id": conversation_id,
            "conversation_run_id": conversation_run_id,
            "recovery_stream": f"/api/v1/conversations/{conversation_id}/stream",
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _execution_output_data(result: Any) -> dict[str, Any] | None:
    serialized = tool_result_to_jsonable(result)
    if isinstance(serialized, dict):
        return serialized
    if isinstance(serialized, str):
        return {"result": serialized, "type": "string"}
    if serialized is None:
        return None
    return {"result": serialized, "type": type(serialized).__name__}


async def _complete_direct_tool_execution_part(
    *,
    conversation_id: str,
    call_id: str,
    result: Any,
    error_info: dict[str, Any] | None,
    status: str,
    seq: int | None,
) -> None:
    output_data = _execution_output_data(result)
    if status == "cancelled":
        if output_data is None:
            output_data = {"cancelled": True}
        else:
            output_data["cancelled"] = True

    try:
        await enqueue_outbox(
            HANDLER_COMPLETE_EXECUTION_PART,
            {
                "part_id": call_id,
                "output_data": output_data,
                "error_info": error_info if status == "failed" else None,
                "status": status,
                "seq": seq,
            },
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"Failed to durably complete direct tool execution conversation_id={conversation_id} call_id={call_id}"
        ) from exc


async def _direct_tool_persisting_stream(
    *,
    event_generator: Any,
    conversation_id: str,
    call_id: str,
    execution_part_started: bool,
) -> AsyncIterator[Any]:
    """Forward direct-tool events only after the terminal row is durable."""
    completion_recorded = False
    completion_attempted = False

    async def record_completion(
        *,
        result: Any,
        error_info: dict[str, Any] | None,
        status: str,
        seq: int | None,
    ) -> None:
        nonlocal completion_attempted, completion_recorded
        if completion_recorded or not execution_part_started:
            return
        completion_attempted = True
        await _complete_direct_tool_execution_part(
            conversation_id=conversation_id,
            call_id=call_id,
            result=result,
            error_info=error_info,
            status=status,
            seq=seq,
        )
        completion_recorded = True

    try:
        async for event in event_generator:
            if isinstance(event, Event) and event.call_id == call_id:
                if event.type == EventType.END and isinstance(event.content, dict):
                    final_result = event.content.get("result")
                    error_info = agent_chat_runtime.error_info_from_end_result(final_result)
                    await record_completion(
                        result=final_result,
                        error_info=error_info,
                        status="failed" if error_info else "completed",
                        seq=event.seq,
                    )
                elif event.type == EventType.ERROR:
                    error_info = agent_chat_runtime.error_info_from_event(event)
                    await record_completion(
                        result=event.content,
                        error_info=error_info,
                        status="cancelled" if error_info.get("error_type") == "OperationCancelled" else "failed",
                        seq=event.seq,
                    )
            yield event
    except asyncio.CancelledError:
        # Guard the completion write so an outbox failure inside
        # ``record_completion`` (which can raise ``RuntimeError`` from
        # ``_complete_direct_tool_execution_part``) doesn't shadow the
        # original cancellation. The bare ``raise`` below must always
        # propagate the CancelledError — that's the asyncio cancellation
        # contract and downstream cleanup depends on it.
        if not completion_recorded and not completion_attempted:
            try:
                await record_completion(
                    result=None,
                    error_info={
                        "error_type": "OperationCancelled",
                        "error_message": "Direct tool execution was cancelled.",
                    },
                    status="cancelled",
                    seq=None,
                )
            except Exception as record_exc:  # noqa: BLE001
                logger.warning(f"record_completion failed during cancellation: {record_exc}")
        raise
    except Exception as exc:  # noqa: BLE001
        # Same guard: preserve the original exception's identity even if
        # the completion write fails.
        if not completion_recorded and not completion_attempted:
            try:
                await record_completion(
                    result=None,
                    error_info={
                        "error_type": redact_text(type(exc).__name__, max_chars=256),
                        "error_message": redact_text(str(exc)),
                    },
                    status="failed",
                    seq=None,
                )
            except Exception as record_exc:  # noqa: BLE001
                logger.warning(f"record_completion failed during error handling: {record_exc}")
        raise
    else:
        if not completion_recorded and not completion_attempted:
            await record_completion(result=None, error_info=None, status="completed", seq=None)


async def _consume_detached_chat_stream(
    *,
    event_generator: Any,
    relay: _DetachedSseRelay,
    conversation_id: str,
    user_id: str | None,
    tenant_name: str,
    agent_id: str | None,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
    conversation_run_id: str | None,
    schedule_memory: bool = True,
) -> None:
    """Consume an agent run independently from the browser's SSE connection.

    The caller flips ``consume_started`` before invoking this consumer and then
    bare-``raise``s on failure, trusting the consumer to own all run/lock/relay/
    watchdog cleanup once consumption is entered.
    """
    await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=event_generator,
        sink=relay,
        conversation_id=conversation_id,
        user_id=user_id,
        tenant_name=tenant_name,
        agent_id=agent_id,
        root_call_id=root_call_id,
        lock_lease=lock_lease,
        conversation_run_id=conversation_run_id,
        schedule_memory=schedule_memory,
        note_progress_func=detached_run_note_progress,
        finish_watchdog=lambda: _finish_detached_run_watchdog(root_call_id),
        error_event_factory=_detached_stream_error_payload,
        finish_run_func=agent_chat_runtime.finish_conversation_run_best_effort,
        schedule_memory_func=schedule_memory_creation,
        record_markers_func=agent_chat_runtime.record_conversation_run_event_markers,
    )


async def _start_detached_sse_response(
    *,
    conversation_id: str,
    root_call_id: str,
    run_detached: Callable[[_DetachedSseRelay], Awaitable[None]],
    description: str,
    accepted_event: dict[str, Any] | None = None,
    event_generator: Any | None = None,
) -> Any:
    """Publish the accepted event and fire ``run_detached`` on a fresh relay.

    Immediate-consume callers (direct tool / sub-agent / non-stream-stream
    chat tail) pass a ``run_detached`` that invokes
    ``_consume_detached_chat_stream`` over an already-built ``event_generator``;
    passing that generator here lets the setup-failure path ``aclose`` it.
    Preflight callers (chat stream) build their generator *inside*
    ``run_detached`` and pass no ``event_generator`` — there is nothing to
    close from this frame on failure.
    """
    # Register the idle watchdog before creating the relay so the relay's attach
    # path can find it and the never-attached fast path cannot arm early.
    await _register_detached_run_watchdog(root_call_id)
    try:
        relay = _DetachedSseRelay(root_call_id=root_call_id, conversation_id=conversation_id)
        if accepted_event is not None:
            await relay.publish(accepted_event)
        response = create_sse_response(relay.stream(), cancel_on_disconnect=False)
        fire_and_forget(run_detached(relay), description=description)
        return response
    except Exception:
        await _finish_detached_run_watchdog(root_call_id)
        if event_generator is not None and hasattr(event_generator, "aclose"):
            with contextlib.suppress(Exception):
                await event_generator.aclose()
        raise


async def _finish_preflight_detached_stream(
    *,
    relay: _DetachedSseRelay,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
) -> None:
    cleanup_error: Exception | None = None
    try:
        if lock_lease is not None:
            try:
                await lock_lease.release()
            except Exception as exc:  # noqa: BLE001 - terminal stream cleanup still needs to finish.
                logger.warning(
                    "Failed to release preflight detached request lock "
                    f"tenant={lock_lease.tenant_id} conversation_id={lock_lease.conversation_id} "
                    f"message_id={lock_lease.message_id}: {exc}"
                )
    finally:
        try:
            await relay.finish()
        except Exception as exc:  # noqa: BLE001 - watchdog cleanup still needs to run.
            cleanup_error = exc
            logger.warning(
                "Failed to finish preflight detached relay",
                event="preflight_detached_stream_cleanup_failed",
                data={
                    "cleanup_step": "relay_finish",
                    "root_call_id": root_call_id,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
                exc_info=True,
            )
        try:
            await _finish_detached_run_watchdog(root_call_id)
        except Exception as exc:  # noqa: BLE001 - preserve visibility into terminal cleanup failures.
            if cleanup_error is None:
                cleanup_error = exc
            logger.warning(
                "Failed to finish preflight detached watchdog",
                event="preflight_detached_stream_cleanup_failed",
                data={
                    "cleanup_step": "watchdog_finish",
                    "root_call_id": root_call_id,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
                exc_info=True,
            )
        if cleanup_error is not None:
            raise cleanup_error


async def _fail_preflight_detached_stream(
    *,
    relay: _DetachedSseRelay,
    conversation_id: str,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
    conversation_run_id: str | None,
    exc: BaseException,
) -> None:
    error_info = enrich_error_info(
        {
            "error_type": redact_text(type(exc).__name__, max_chars=256),
            "error_message": redact_text(str(exc)),
            "root_call_id": root_call_id,
        },
        exc=exc if isinstance(exc, Exception) else None,
        request_id=root_call_id,
    )
    try:
        await _persist_error_assistant_message(
            conversation_id,
            error_info.get("error_type", "ExecutionError"),
            error_info.get("error_message", "Execution failed."),
            error_info,
        )
    except Exception as persist_exc:  # noqa: BLE001 - preserve the stream failure path.
        logger.warning(f"Failed to persist preflight stream error for conversation_id={conversation_id}: {persist_exc}")
    try:
        await relay.publish(_detached_stream_error_payload(root_call_id, error_info))
    finally:
        try:
            await agent_chat_runtime.finish_conversation_run_best_effort(
                run_id=conversation_run_id,
                status="failed",
                error_info=error_info,
            )
        finally:
            await _finish_preflight_detached_stream(
                relay=relay,
                root_call_id=root_call_id,
                lock_lease=lock_lease,
            )


async def _recover_duplicate_detached_stream(
    *,
    relay: _DetachedSseRelay,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
) -> bool:
    existing_response = await _existing_chat_response_payload(conversation_id, message_id)
    if existing_response is None:
        return False
    try:
        await relay.publish(_existing_chat_stream_event(existing_response))
    finally:
        await _finish_preflight_detached_stream(
            relay=relay,
            root_call_id=root_call_id,
            lock_lease=lock_lease,
        )
    return True


async def _execute_prepared_run(
    *,
    lifecycle: _ExecutionLifecycle,
    conversation_id: str,
    message_id: str,
    user_id: str,
    tenant_name: str,
    agent_id: str | None,
    stream: bool,
    surface: str,
    event_generator: Any,
    schedule_memory: bool,
    persist_error_on_failure: bool,
    cancelled_message: str,
    build_non_stream_response: Callable[[list[Any], str, dict[str, Any] | None], Awaitable[dict[str, Any]]],
    detached_description: str,
) -> Any:
    """Run an already-prepared agent generator to a terminal HTTP response.

    Shared tail for the chat / direct-tool / direct-sub-agent endpoints once
    each has done its own prep (auth, conversation resolve, agent input,
    ``lifecycle.run_id`` from ``start_conversation_run``). The lifecycle's
    exactly-once lock/slot release is preserved across every exit:

    * **Stream** — hand the generator to the detached SSE consumer, which owns
      the lease (passed through ``lifecycle.lock_lease``) and releases it when
      consumption finishes; ``hand_off()`` flips the lifecycle so the request's
      own ``release_lock_if_unhanded``/``fail`` become no-ops.
    * **Non-stream success** — the shielded run task owns the lease release
      (eagerly, in its ``finally``) and ``hand_off()`` is flipped before the
      shield await so a client disconnect does not strand the lease.
    * **Non-stream client disconnect** — the shielded task keeps running and
      is adopted so it completes, persists, and releases the lease; the
      handler re-raises ``CancelledError`` with the lease already handed off.
    * **Setup failure before hand-off** — control returns to the caller's
      except ladder with the lease still held, where ``fail`` /
      ``release_lock_if_unhanded`` release it exactly once.
    """
    if stream:
        response = await _start_detached_sse_response(
            conversation_id=conversation_id,
            root_call_id=lifecycle.runtime_call_id,
            event_generator=event_generator,
            run_detached=lambda relay: _consume_detached_chat_stream(
                event_generator=event_generator,
                relay=relay,
                conversation_id=conversation_id,
                user_id=user_id,
                tenant_name=tenant_name,
                agent_id=agent_id,
                root_call_id=lifecycle.runtime_call_id,
                lock_lease=lifecycle.lock_lease,
                conversation_run_id=lifecycle.run_id,
                schedule_memory=schedule_memory,
            ),
            description=detached_description,
        )
        lifecycle.hand_off()
        return response

    # Consume the agent run in a dedicated task shielded from request
    # cancellation: a client disconnect (e.g. the caller's HTTP timeout) must
    # not cancel the run mid-flight. Explicit cancels are unaffected.
    execution_task = asyncio.create_task(
        _execute_non_stream_run(
            event_generator=event_generator,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=user_id,
            tenant_name=tenant_name,
            agent_id=agent_id,
            root_call_id=lifecycle.runtime_call_id,
            run_id=lifecycle.run_id,
            schedule_memory=schedule_memory,
            lock_lease=lifecycle.lock_lease,
            persist_error_on_failure=persist_error_on_failure,
            cancelled_message=cancelled_message,
            build_response=build_non_stream_response,
        ),
        name=f"non_stream_{surface}_{lifecycle.runtime_call_id}",
    )
    lifecycle.hand_off()
    try:
        return await asyncio.shield(execution_task)
    except asyncio.CancelledError:
        if not execution_task.done():
            # Client disconnected mid-run. Adopt the still-running task so it
            # completes, persists the run, and drains on shutdown.
            async def _await_orphaned_execution() -> None:
                await execution_task

            fire_and_forget(
                _await_orphaned_execution(),
                description=f"client-disconnected non-stream {surface} execution {conversation_id}",
            )
        raise


# --- Context preload ---


@router.post("/context/preload", summary="Preload Current User Context", operation_id="preload_current_user_context")
async def preload_context(
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Preload cacheable dynamic blocks for the current user.

    Frontend calls this when the chat page opens so CRM profile, tasks,
    and knowledge-base context data are cached before the first message.
    """
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings = await _load_user_settings(current_user.auth0_user_id)

    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        set_personalization(personalization_data)

    # Required for available_<r>s blocks' junction-grant query — without
    # it they short-circuit to "" and the warm cache is empty.
    agent = await require_main_agent()
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)

    all_db_prompt_blocks = await _with_timeout(
        load_db_prompt_blocks(None, include_disabled=True),
        _GATHER_TIMEOUT_CONTEXT_BLOCKS,
        [],
        "preload_context_prompt_block_rows",
    )
    root_task = asyncio.create_task(
        _build_prompt_block_sources_for_agent(
            agent,
            prompt_configs={},
            preload_only=True,
            label="preload_context_blocks:MainAgent",
            db_prompt_blocks=all_db_prompt_blocks,
        )
    )
    sub_agent_tasks = [
        asyncio.create_task(
            _build_prompt_block_sources_for_agent(
                sub_agent,
                prompt_configs={},
                preload_only=True,
                label=f"preload_context_blocks:{sub_agent.name}",
                db_prompt_blocks=all_db_prompt_blocks,
            )
        )
        for sub_agent_id, sub_agent in await _load_child_sub_agents(agent)
    ]
    await asyncio.gather(root_task, *sub_agent_tasks)
    return {"status": "ok"}


# =============================================================================
# AGENT EXECUTION
# =============================================================================


@router.post("/{id}/chat")
async def chat_with_agent(
    request: BaseAgentRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth)."""
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
    )


async def _chat_with_agent_impl(
    *,
    request: BaseAgentRequest,
    id: str,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    machine_scope_overrides: tuple[str, ...] | None = None,
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth).

    User tokens propagate to downstream tools; machine principals run
    with tenant/user context only and use internal proxy auth where
    supported.
    """
    _persisted_conversation_id: str | None = None
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    chat_setup_tasks: list[asyncio.Task[Any]] = []
    try:
        accepted_machine_scopes = (MACHINE_AGENT_CHAT_SCOPE, *(machine_scope_overrides or ()))
        require_user_or_scoped_machine_principal_any(
            current_user,
            required_scopes=accepted_machine_scopes,
            detail="Machine token is missing required scope for agent chat execution.",
        )
        # Dedup lock first — reject duplicates before any expensive DB work.
        # ``message_id`` is always client-supplied, so even a first message (no
        # continuation token) is deduped: continuations key on their real
        # conversation id, first messages key on the new-thread namespace per
        # tenant. Without this a retried first message would skip the lock and
        # create a second conversation + double-bill.
        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else NON_STREAM_REQUEST_LOCK_TTL_SEC
        lifecycle = await _acquire_request_lock_and_slot(
            current_user=current_user,
            stream=request.stream,
            lock_conversation_id=_chat_request_lock_conversation_id(
                requested_conversation_id, user_id=current_user.auth0_user_id
            ),
            lock_message_id=message_id,
            lock_ttl_sec=request_lock_ttl_sec,
            duplicate_detail=(
                "Duplicate request: a previous chat submission with this "
                "message_id is still processing. Wait for it to complete or "
                "fetch the conversation state via "
                "GET /api/v1/conversations/{conversation_id}/stream."
            ),
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )

        user_settings, agent = await _init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=id,
        )

        # Apply DB-stored user defaults; validate model against the registry
        # so a stale persisted value doesn't produce opaque LLM errors.
        _apply_user_setting_defaults(request, user_settings, include_model=True)

        # Personalization needs to be set before the parallel gather below
        # — dynamic blocks read it during prompt assembly.
        personalization_data = _extract_personalization(user_settings) if agent.name == MAIN_AGENT_NAME else None
        personalization_data = _apply_main_agent_personalization(request, personalization_data)
        if personalization_data is not None:
            set_personalization(personalization_data)
        set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)

        # Required for the available_<r>s prompt blocks to resolve their
        # junction-grant query during the pre-LLM gather; without it the
        # LLM never sees the agent's skill/artifact/KB catalog. Pair with
        # ``set_agent_name`` so any LLM call made during the gather (e.g.
        # a prompt block that runs an LLM completion) attributes to this
        # agent — Agent.run will overwrite both at turn entry, but the
        # gather happens first.
        if agent._db_agent_id:
            set_agent_id(agent._db_agent_id)
        set_agent_name(agent.name)
        agent_db_id = _resolve_agent_db_id(agent, id)

        # Per-call allowlist — narrows the catalog rendering.
        if request.skills is not None:
            set_skills(request.skills)
        if request.artifacts is not None:
            set_artifacts(request.artifacts)
        tool_approval_policy_context = _resolve_and_validate_tools(agent, request, current_user)

        async def _resolve_allowed_kb_ids() -> Any:
            return await resolve_requested_agent_knowledge_base_scope(
                db=await get_database() if request.knowledge_bases else None,
                agent_db_id=agent._db_agent_id,
                agent_name=agent.name,
                requested_kb_ids=request.knowledge_bases,
                current_user=current_user,
            )

        allowed_kb_ids_task = asyncio.create_task(_resolve_allowed_kb_ids())
        artifact_types_task = asyncio.create_task(prime_tenant_artifact_types_best_effort(current_user.tenant_name))
        chat_setup_tasks = [allowed_kb_ids_task, artifact_types_task]

        allowed_kb_ids: list[str] | None = None
        if request.knowledge_bases:
            # Non-empty KB selections can fail authorization; preserve the
            # contract that denied KBs reject before conversation access or
            # creation. Omitted/empty selections cannot deny and continue to
            # overlap with conversation resolution below.
            allowed_kb_ids = await allowed_kb_ids_task
            set_knowledge_bases(allowed_kb_ids)

        # Prime per-tenant artifact-type cache so streaming middleware
        # buffers tenant-created XML tags. It is independent of conversation
        # resolution and prompt-context assembly, so it runs in parallel and
        # is awaited before the agent stream can be consumed.

        (
            conv_metadata,
            origin_type,
            origin_id,
            origin_metadata,
            access_grants,
            context_refs,
        ) = _conversation_creation_payload_from_request(
            request,
            default_origin_type="user_chat",
            default_surface="playground",
        )
        resolve_result = await _resolve_or_create_conversation(
            requested_conversation_id=requested_conversation_id,
            current_user=current_user,
            agent_id=agent_db_id,
            title=request.title or "New Conversation",
            metadata=conv_metadata,
            origin_type=origin_type,
            origin_id=origin_id,
            origin_metadata=origin_metadata,
            access_grants=access_grants,
            context_refs=context_refs,
            managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
        )
        is_new_conversation = resolve_result.was_created
        conversation = resolve_result.conversation
        conversation_id = conversation.id
        tag_span("conversation_id", conversation_id)
        # A just-created conversation cannot already hold this turn's part, so
        # skip the two guaranteed-miss dedup queries (get_conversation_part +
        # list_runs) on its TTFT-critical first turn. The continuation-path
        # check is not moved behind the accepted event: the upfront hit returns
        # a direct replay/recovery response via _existing_chat_turn_response,
        # whose shape differs from the background _recover_duplicate_detached_stream
        # relay path — deferring it would change the duplicate-response contract.
        if not is_new_conversation and not request.regenerate_after_user_part_id:
            existing_response = await _existing_chat_response_payload(conversation_id, message_id)
            if existing_response is not None:
                await _cancel_and_drain_tasks(chat_setup_tasks)
                response = await _existing_chat_turn_response(
                    existing_response=existing_response,
                    stream=request.stream,
                    lock_lease=lifecycle.lock_lease,
                )
                lifecycle.hand_off()
                return response

        # Serialize turns on an existing conversation. Regenerate is exempt — it
        # deliberately supersedes any in-flight run — and brand-new
        # conversations cannot have a concurrent turn yet.
        if not request.regenerate_after_user_part_id and not is_new_conversation:
            await _guard_conversation_turn_serialization(
                lifecycle=lifecycle,
                current_user=current_user,
                conversation_id=conversation_id,
                lock_ttl_sec=request_lock_ttl_sec,
            )

        if not request.knowledge_bases and not request.stream:
            allowed_kb_ids = await allowed_kb_ids_task
            if allowed_kb_ids is not None:
                set_knowledge_bases(allowed_kb_ids)

        if request.stream:
            runtime_call_id = _runtime_call_id(request, "agent")
            lifecycle.runtime_call_id = runtime_call_id
            background_lock_lease = lifecycle.lock_lease

            async def _run_stream_after_accepted(relay: _DetachedSseRelay) -> None:
                conversation_run_id: str | None = None
                consume_started = False
                try:
                    await _ensure_runtime_call_id_available(runtime_call_id)
                    background_allowed_kb_ids = allowed_kb_ids
                    if not request.knowledge_bases:
                        background_allowed_kb_ids = await allowed_kb_ids_task
                        if background_allowed_kb_ids is not None:
                            set_knowledge_bases(background_allowed_kb_ids)
                    prepared_run = await _prepare_agent_chat_run(
                        request=request,
                        current_user=current_user,
                        agent=agent,
                        request_agent_id=id,
                        agent_db_id=agent_db_id,
                        user_settings=user_settings,
                        allowed_kb_ids=background_allowed_kb_ids,
                        conversation=conversation,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        is_new_conversation=is_new_conversation,
                        origin_type=origin_type,
                    )
                    await artifact_types_task
                    if tool_approval_policy_context is not None:
                        prepared_run.request_context.tool_approval_policies = tool_approval_policy_context
                    if prepared_run.should_auto_title and _conversation_needs_auto_title(conversation):
                        fire_and_forget(
                            _generate_title_background(conversation_id, request.message),
                            description="generate conversation title",
                        )
                    kwargs = _build_runtime_kwargs(
                        request,
                        include_capability_overrides=True,
                        include_llm_overrides=True,
                    )
                    conversation_run_id = await agent_chat_runtime.start_conversation_run(
                        conversation_id=conversation_id,
                        message_id=message_id,
                        root_call_id=runtime_call_id,
                        user_id=current_user.auth0_user_id,
                        agent_id=agent_db_id,
                        stream=True,
                        origin_type=origin_type,
                        client_call_id=request.call_id,
                    )
                    conversation_run_id = _require_stream_conversation_run(
                        conversation_run_id,
                        surface="Agent chat",
                    )
                    # Run row now exists — the in-flight-run query gates further
                    # submits, so drop the conversation-turn lock for the next
                    # legitimate turn instead of holding it for the run.
                    await lifecycle.release_conversation_turn_lock()
                    # The accepted event was published before the run row
                    # existed, so relay the run id now that it does — clients
                    # need it to target /cancel/run/{run_id}.
                    await relay.publish(
                        _stream_run_started_event(
                            conversation_id=conversation_id,
                            root_call_id=runtime_call_id,
                            conversation_run_id=conversation_run_id,
                        )
                    )
                    event_generator = agent.run(
                        input=prepared_run.agent_input,
                        stream=True,
                        verbose=request.verbose,
                        call_id=runtime_call_id,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        conversation_history=prepared_run.conversation_history,
                        conversation_history_seq_map=prepared_run.conversation_history_seq_map,
                        capability_query=request.message,
                        request_context=prepared_run.request_context,
                        initial_seq=prepared_run.initial_seq,
                        history_preloaded=True,
                        preloaded_last_response=prepared_run.preloaded_last_response,
                        last_response_prechecked=True,
                        allow_background_cold_start_summary=True,
                        **kwargs,
                    )
                    consume_started = True
                    await _consume_detached_chat_stream(
                        event_generator=event_generator,
                        relay=relay,
                        conversation_id=conversation_id,
                        user_id=current_user.auth0_user_id,
                        tenant_name=current_user.tenant_name,
                        agent_id=agent._db_agent_id,
                        root_call_id=runtime_call_id,
                        lock_lease=background_lock_lease,
                        conversation_run_id=conversation_run_id,
                        schedule_memory=prepared_run.schedule_memory,
                    )
                except BaseException as exc:
                    if consume_started:
                        raise
                    # Preflight failed before (or while) the run row was created;
                    # free the conversation-turn lock so the retry isn't blocked.
                    await lifecycle.release_conversation_turn_lock()
                    await _cancel_and_drain_tasks(chat_setup_tasks)
                    if isinstance(exc, HTTPException) and _is_duplicate_user_message_error(exc):
                        recovered = await _recover_duplicate_detached_stream(
                            relay=relay,
                            conversation_id=conversation_id,
                            message_id=message_id,
                            root_call_id=runtime_call_id,
                            lock_lease=background_lock_lease,
                        )
                        if recovered:
                            return
                    await _fail_preflight_detached_stream(
                        relay=relay,
                        conversation_id=conversation_id,
                        root_call_id=runtime_call_id,
                        lock_lease=background_lock_lease,
                        conversation_run_id=conversation_run_id,
                        exc=exc,
                    )
                    if isinstance(exc, asyncio.CancelledError):
                        raise

            response = await _start_detached_sse_response(
                conversation_id=conversation_id,
                root_call_id=runtime_call_id,
                accepted_event=_stream_accepted_event(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    root_call_id=runtime_call_id,
                    conversation_run_id=None,
                ),
                run_detached=_run_stream_after_accepted,
                description=f"detached chat execution {conversation_id}",
            )
            lifecycle.hand_off()
            return response

        # Parallel pre-LLM setup — history, attachments, entities, KB search,
        # and dynamic blocks are all independent. The conversation row is
        # resolved up-front because everything downstream needs its id.
        try:
            prepared_run = await _prepare_agent_chat_run(
                request=request,
                current_user=current_user,
                agent=agent,
                request_agent_id=id,
                agent_db_id=agent_db_id,
                user_settings=user_settings,
                allowed_kb_ids=allowed_kb_ids,
                conversation=conversation,
                conversation_id=conversation_id,
                message_id=message_id,
                is_new_conversation=is_new_conversation,
                origin_type=origin_type,
            )
        except HTTPException as exc:
            if request.regenerate_after_user_part_id or not _is_duplicate_user_message_error(exc):
                raise
            existing_response = await _existing_chat_response_payload(conversation_id, message_id)
            if existing_response is None:
                raise
            await lifecycle.release_conversation_turn_lock()
            await _cancel_and_drain_tasks(chat_setup_tasks)
            response = await _existing_chat_turn_response(
                existing_response=existing_response,
                stream=request.stream,
                lock_lease=lifecycle.lock_lease,
            )
            lifecycle.hand_off()
            return response
        await artifact_types_task
        if tool_approval_policy_context is not None:
            prepared_run.request_context.tool_approval_policies = tool_approval_policy_context
        _persisted_conversation_id = conversation_id

        kwargs = _build_runtime_kwargs(
            request,
            include_capability_overrides=True,
            include_llm_overrides=True,
        )
        lifecycle.runtime_call_id = _runtime_call_id(request, "agent")
        await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)
        lifecycle.run_id = await agent_chat_runtime.start_conversation_run_best_effort(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=lifecycle.runtime_call_id,
            user_id=current_user.auth0_user_id,
            agent_id=agent_db_id,
            stream=False,
            origin_type=origin_type,
            client_call_id=request.call_id,
        )
        # Run row exists (or run tracking is down and this turn proceeds
        # anyway); either way the check-then-create window is closed, so free
        # the conversation-turn lock for the next legitimate turn.
        await lifecycle.release_conversation_turn_lock()
        event_generator = agent.run(
            input=prepared_run.agent_input,
            stream=False,
            verbose=request.verbose,
            call_id=lifecycle.runtime_call_id,
            conversation_id=conversation_id,
            # Pass the persisted user message part ID so downstream tools can
            # attribute artifact writes/updates to the originating request.
            message_id=message_id,
            conversation_history=prepared_run.conversation_history,
            conversation_history_seq_map=prepared_run.conversation_history_seq_map,
            capability_query=request.message,
            request_context=prepared_run.request_context,
            initial_seq=prepared_run.initial_seq,
            history_preloaded=True,
            # Skip ResponseChainManager's DB lookup — already loaded the
            # conversation row above for checkpoint windowing.
            preloaded_last_response=prepared_run.preloaded_last_response,
            last_response_prechecked=True,
            allow_background_cold_start_summary=True,
            **kwargs,
        )

        if prepared_run.should_auto_title and _conversation_needs_auto_title(conversation):
            fire_and_forget(
                _generate_title_background(conversation_id, request.message),
                description="generate conversation title",
            )

        async def _build_chat_response(
            events: list[Any], final_status: str, error_info: dict[str, Any] | None
        ) -> dict[str, Any]:
            return await _chat_response_payload(
                events=events,
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                run_status=final_status,
                error_info=error_info,
                origin_metadata=origin_metadata,
            )

        return await _execute_prepared_run(
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=current_user.auth0_user_id,
            tenant_name=current_user.tenant_name,
            agent_id=agent._db_agent_id,
            stream=False,
            surface="chat",
            event_generator=event_generator,
            schedule_memory=prepared_run.schedule_memory,
            persist_error_on_failure=True,
            cancelled_message="Agent chat request was cancelled.",
            build_non_stream_response=_build_chat_response,
            detached_description=f"detached chat execution {conversation_id}",
        )

    except asyncio.CancelledError:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        await lifecycle.release_lock_if_unhanded()
        # After handoff the run outlives this request: the detached consumer
        # (stream) or the shielded execution task (non-stream) owns
        # finalization, so a client disconnect must not mark it cancelled.
        await lifecycle.fail(
            status="cancelled",
            error_info={
                "error_type": "CancelledError",
                "error_message": "Agent chat request was cancelled.",
            },
        )
        raise
    except HTTPException as http_exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        http_error_info = _error_info(http_exc, lifecycle.runtime_call_id)
        # Release critical capacity guards before best-effort persistence:
        # cancellation during the persistence awaits must not strand the lock
        # or SSE slot until TTL.
        await lifecycle.release_lock_if_unhanded()
        await lifecycle.fail(status="failed", error_info=http_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=_http_exception_message(http_exc),
                error_info=http_error_info,
            )
        raise
    except HistoryBudgetExceeded as exc:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        # Surface as 413 Payload Too Large rather than a generic 500 so callers
        # can distinguish "the model can't fit one message" from a server bug.
        detail = _history_budget_error_detail(exc)
        history_error_info = _error_info(exc, lifecycle.runtime_call_id)
        await lifecycle.release_lock_if_unhanded()
        await lifecycle.fail(status="failed", error_info=history_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type="HistoryBudgetExceeded",
                error_message=detail,
                error_info=history_error_info,
            )
        raise HTTPException(status_code=413, detail=detail) from exc
    except Exception as e:
        await _cancel_and_drain_tasks(chat_setup_tasks)
        logger.exception("Error chatting with agent")
        internal_error_info = _error_info(e, lifecycle.runtime_call_id)
        await lifecycle.release_lock_if_unhanded()
        await lifecycle.fail(status="failed", error_info=internal_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
                error_info=internal_error_info,
            )
        raise HTTPException(status_code=500, detail="Internal error") from e


@internal_router.post("/{id}/chat")
async def chat_with_agent_internal(
    request: BaseAgentRequest,
    id: str = Path(..., description="The agent ID"),
    current_principal: Auth0User = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Execute an agent chat turn for internal evaluators using machine auth."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_CHAT_SCOPE,
        detail="Internal eval chat endpoint requires a machine principal.",
    )
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_principal,
        credentials=credentials,
        machine_scope_overrides=(MACHINE_EVAL_CHAT_SCOPE,),
    )


async def _load_sub_agent_child_ids() -> set[str]:
    """Return agent IDs that are children in agent_subagents."""
    db = await get_database()
    try:
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT DISTINCT child_id::text FROM agent_subagents WHERE is_active = true")
            )
            return {str(row[0]) for row in rows if row and row[0]}
    except (RuntimeError, ValueError, OSError, SQLAlchemyError) as exc:
        error_id = f"eval-subagent-filter-{uuid.uuid4().hex[:12]}"
        logger.error(
            "Failed to load sub-agent IDs for eval listing",
            event="eval_agents.subagent_filter_failed",
            data={"error_id": error_id, "error": str(exc)},
        )
        raise HTTPException(
            status_code=503,
            detail=f"Unable to apply eval sub-agent filter. error_id={error_id}",
        ) from exc


@internal_router.get("/agents")
async def list_eval_agents_internal(
    current_principal: Auth0User = Depends(get_current_principal),
    include_subagents: bool = Query(
        False,
        description="When true, include sub-agents in the returned eval target list.",
    ),
):
    """List active agents for machine-authenticated eval runners."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_AGENTS_SCOPE,
        detail="Internal eval agents endpoint requires a machine principal.",
    )

    registry = get_agent_registry()
    agent_configs = await registry.list_active_agents(include_system_agents=True)
    if not include_subagents:
        child_ids = await _load_sub_agent_child_ids()
        if child_ids:
            agent_configs = [cfg for cfg in agent_configs if str(cfg.id) not in child_ids]

    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )

    overrides = await get_agent_display_name_overrides()
    agents: list[dict[str, str | None]] = []
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, BaseException) or agent is None:
            continue
        display_name = resolve_agent_display_name(
            name=agent.name,
            decorator_label=getattr(agent, "label", None),
            tenant_override=overrides.get(agent.name),
        )
        agents.append(
            {
                "id": cfg.id,
                "name": agent.name,
                "display_name": display_name,
            }
        )

    return {"agents": agents}


# --- Tool execution ---


@router.post("/{id}/tools/{tool_id}/run", name="run_tool")
async def run_tool_directly(
    request: ToolCallRequest,
    id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID or name"),
    idempotency_key_header: str | None = Header(None, alias="Idempotency-Key"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Run a tool directly with the given arguments (tenant-scoped with bearer token)."""
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    try:
        await _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

        agent = await get_agent_by_id(id)
        tool_owner = agent
        if tool_owner._db_agent_id:
            set_agent_id(tool_owner._db_agent_id)
            set_agent_name(tool_owner.name)

        # Try to look up tool by ID (UUID) first, then by name
        tool = None
        is_uuid = False
        try:
            uuid.UUID(tool_id)
            is_uuid = True
            tool = agent.tool_manager.get_tool_by_id(tool_id)
        except (ValueError, TypeError):
            # Not a valid UUID - try looking up by name
            tool = agent.tool_manager.get_tool(tool_id)

        # If tool not found on main agent, search sub-agents by the same identifier.
        if not tool:
            sub_agent_ids = agent.list_sub_agent_ids()
            sub_agents = await asyncio.gather(
                *(agent.get_sub_agent(sid) for sid in sub_agent_ids),
                return_exceptions=True,
            )
            for sub_agent in sub_agents:
                if isinstance(sub_agent, BaseException):
                    logger.debug(f"Sub-agent load failed during tool lookup: {sub_agent}")
                    continue
                if not sub_agent:
                    continue
                if is_uuid:
                    tool = sub_agent.tool_manager.get_tool_by_id(tool_id)
                else:
                    tool = sub_agent.tool_manager.get_tool(tool_id)
                if tool:
                    tool_owner = sub_agent
                    logger.info(f"Found tool '{tool_id}' on sub-agent '{sub_agent.name}'")
                    break

        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")
        if getattr(tool, "role", None) == ExecutionType.SUB_AGENT:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{tool.name}' is a sub-agent. Use "
                    f"/api/v1/agent/{id}/subagents/{tool.id}/run for direct sub-agent execution."
                ),
            )
        _reject_direct_tool_non_blocking(request)
        try:
            require_tool_runtime_policy(
                tool_name=tool.name,
                auth=getattr(tool, "auth", None),
                supports_async=getattr(tool, "supports_async", False),
                blocking=True,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        agent_scope_id = _resolve_agent_db_id(agent, id)
        # Unconditional so a sub-agent owner without ``_db_agent_id``
        # clears the parent's value set above instead of letting it
        # leak into the tool's execution context. Same applies to the
        # name — without the paired clear, a tool routed to a sub-agent
        # would still attribute LLM calls to the parent.
        set_agent_id(tool_owner._db_agent_id)
        set_agent_name(tool_owner.name)
        tool_owner_db_id = _resolve_agent_db_id(tool_owner, id)

        idempotency_key = _direct_tool_idempotency_key(request, idempotency_key_header)
        message_id = request.message_id or idempotency_key or f"msg_{uuid.uuid4().hex}"

        # Idempotency lock first — only client-supplied ``idempotency_key``
        # requests get dedup, and they short-circuit before any DB work to
        # avoid creating a conversation row for a duplicate retry. The lock
        # keys on (agent, tool, idempotency_key) since the actual conversation
        # id is server-generated and not known yet. One-shot direct tool calls
        # (random ``message_id``) skip the lock — there's nothing meaningful
        # to dedup against.
        lock_id = idempotency_key
        lock_conversation_key = f"direct_tool:{id}:{tool_id}"
        lifecycle = await _acquire_request_lock_and_slot(
            current_user=current_user,
            stream=request.stream,
            lock_conversation_id=lock_conversation_key if lock_id else None,
            lock_message_id=lock_id,
            lock_ttl_sec=DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30,
            duplicate_detail="Duplicate direct tool request: idempotency_key is already processing.",
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )

        # Wrap *everything* between the lock acquisition and the existing
        # streaming/non-streaming try-finally blocks in this outer
        # try/finally so an exception in `run_kwargs` construction or
        # `tool.run()` releases the lock instead of leaking it for `ttl_sec`.
        # The streaming path hands the lifecycle to the detached stream so the
        # generator's own finally doesn't double-release the request lock.
        try:
            # Resolve the conversation now that the duplicate dedup gate has
            # passed. With ``idempotency_key`` set we stamp ``origin_id`` so
            # the same idempotent retry maps onto the same conversation row
            # even across processes/restarts (the in-memory lock above only
            # guards live concurrent requests).
            (
                conv_metadata,
                origin_type,
                origin_id,
                origin_metadata,
                access_grants,
                context_refs,
            ) = _conversation_creation_payload_from_request(
                request,
                default_origin_type="direct_tool_chat",
                default_surface="direct_tool",
                extra_metadata={
                    "direct_tool": True,
                    "tool_id": tool_id,
                    "tool_name": tool.name,
                },
            )
            if request.conversation_id is None and idempotency_key:
                origin_id = f"{id}:{tool_id}:{idempotency_key}"
            conversation = (
                await _resolve_or_create_conversation(
                    requested_conversation_id=request.conversation_id,
                    current_user=current_user,
                    agent_id=agent_scope_id,
                    metadata=conv_metadata,
                    origin_type=origin_type,
                    origin_id=origin_id,
                    origin_metadata=origin_metadata,
                    access_grants=access_grants,
                    context_refs=context_refs,
                    managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
                )
            ).conversation
            conversation_id = conversation.id
            lifecycle.runtime_call_id = build_call_id("tool")
            await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)

            if request.stream:
                lifecycle.run_id = await agent_chat_runtime.start_conversation_run(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    root_call_id=lifecycle.runtime_call_id,
                    user_id=current_user.auth0_user_id,
                    agent_id=tool_owner_db_id,
                    stream=True,
                    origin_type=origin_type,
                )
                lifecycle.run_id = _require_stream_conversation_run(lifecycle.run_id, surface="Direct tool")
            else:
                lifecycle.run_id = await agent_chat_runtime.start_conversation_run_best_effort(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    root_call_id=lifecycle.runtime_call_id,
                    user_id=current_user.auth0_user_id,
                    agent_id=tool_owner_db_id,
                    stream=False,
                    origin_type=origin_type,
                )

            tool_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
            execution_part_started = False
            await ExecutionService.start_execution_part(
                call_id=lifecycle.runtime_call_id,
                conversation_id=conversation_id,
                tool_name=tool.name,
                part_type="tool_request",
                input_data=request.arguments,
                parent_call_id=None,
                root_call_id=lifecycle.runtime_call_id,
                display_metadata=tool.get_display_metadata() if hasattr(tool, "get_display_metadata") else None,
                seq=tool_seq,
                status="running",
            )
            execution_part_started = True

            run_kwargs: dict[str, Any] = {
                "input": request.arguments,
                "call_id": lifecycle.runtime_call_id,
                "root_call_id": lifecycle.runtime_call_id,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "stream": request.stream,
            }
            if tool_owner.tool_manager.has_approval_override(tool.name):
                run_kwargs["approval_config_override"] = tool_owner.tool_manager.get_approval_override(tool.name)
            if request.mcp_use_user_credential:
                run_kwargs["mcp_use_user_credential"] = True

            event_generator = _direct_tool_persisting_stream(
                event_generator=tool.run(**run_kwargs),
                conversation_id=conversation_id,
                call_id=lifecycle.runtime_call_id,
                execution_part_started=execution_part_started,
            )

            async def _build_direct_tool_response(
                events: list[Any], _final_status: str, _error: dict[str, Any] | None
            ) -> dict[str, Any]:
                return {"events": events, "conversation_id": conversation_id, "message_id": message_id}

            return await _execute_prepared_run(
                lifecycle=lifecycle,
                conversation_id=conversation_id,
                message_id=message_id,
                user_id=current_user.auth0_user_id,
                tenant_name=current_user.tenant_name,
                agent_id=getattr(tool_owner, "_db_agent_id", None),
                stream=request.stream,
                surface="direct_tool",
                event_generator=event_generator,
                schedule_memory=False,
                persist_error_on_failure=False,
                cancelled_message="Direct tool request was cancelled.",
                build_non_stream_response=_build_direct_tool_response,
                detached_description=f"detached direct tool execution {conversation_id}",
            )
        finally:
            await lifecycle.release_lock_if_unhanded()

    except asyncio.CancelledError:
        await lifecycle.fail(
            status="cancelled",
            error_info={"error_type": "CancelledError", "error_message": "Direct tool request was cancelled."},
        )
        raise
    except HTTPException as http_exc:
        http_error_info = _error_info(http_exc, lifecycle.runtime_call_id)
        await lifecycle.fail(status="failed", error_info=http_error_info)
        raise
    except Exception as e:
        await lifecycle.fail(
            status="failed",
            error_info={
                "error_type": redact_text(type(e).__name__, max_chars=256),
                "error_message": redact_text(str(e)),
            },
        )
        logger.exception("Error running tool")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/{id}/subagents/{subagent_id}/run", name="run_sub_agent")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Run a sub-agent directly with the given message (tenant-scoped with bearer token)."""
    _persisted_conversation_id: str | None = None
    lifecycle = _ExecutionLifecycle(tenant_name=current_user.tenant_name)
    try:
        user_settings, agent = await _init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=id,
        )

        sub_agent = await require_sub_agent(agent, subagent_id)
        if request.regenerate_after_user_part_id:
            raise HTTPException(
                status_code=400,
                detail="regenerate_after_user_part_id is only supported by the main chat endpoint.",
            )
        if sub_agent._db_agent_id:
            set_agent_id(sub_agent._db_agent_id)
        set_agent_name(sub_agent.name)
        sub_agent_db_id = _resolve_agent_db_id(sub_agent, subagent_id)
        tool_approval_policy_context = _resolve_and_validate_tools(sub_agent, request, current_user)

        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30
        lifecycle = await _acquire_request_lock_and_slot(
            current_user=current_user,
            stream=request.stream,
            lock_conversation_id=requested_conversation_id,
            lock_message_id=message_id,
            lock_ttl_sec=request_lock_ttl_sec,
            duplicate_detail=(
                "Duplicate request: a previous direct sub-agent submission with this "
                "conversation_id and message_id is still processing. Wait for it to complete "
                "or fetch the conversation state via GET /api/v1/conversations/{conversation_id}/stream."
            ),
            duplicate_error_code=ERROR_CODE_DUPLICATE_IN_FLIGHT,
        )

        # New-thread requests skip the request lock because there is no stable
        # client conversation id to key on before the server-generated row
        # exists (the chat endpoint additionally dedups first submits via the
        # per-user new-thread lock namespace; that first-submit dedup is not
        # ported here — turn serialization for EXISTING conversations below is).
        # Origin-based dedup still catches same-origin retries during
        # resolution below.
        #
        # The conversation is persisted under the sub-agent's id so the
        # sub-agent's per-agent-scoped recall
        # (auto-recall + ``search_past_conversations`` + ``read_conversation``)
        # can see it on later turns. Sub-agent invocations from inside a
        # parent's turn keep the parent's conversation id — that path goes
        # through ``part_type='sub_agent'`` parts, not this endpoint.
        (
            conv_metadata,
            origin_type,
            origin_id,
            origin_metadata,
            access_grants,
            context_refs,
        ) = _conversation_creation_payload_from_request(
            request,
            default_origin_type="direct_sub_agent_chat",
            default_surface="direct_sub_agent",
            extra_metadata={
                "direct_sub_agent": True,
                "sub_agent_id": subagent_id,
            },
        )
        resolve_result = await _resolve_or_create_conversation(
            requested_conversation_id=requested_conversation_id,
            current_user=current_user,
            agent_id=sub_agent_db_id,
            metadata=conv_metadata,
            origin_type=origin_type,
            origin_id=origin_id,
            origin_metadata=origin_metadata,
            access_grants=access_grants,
            context_refs=context_refs,
            managed_access_grant_sources=_managed_access_grant_sources_for_request(request),
        )
        is_new_conversation = resolve_result.was_created
        conversation = resolve_result.conversation
        conversation_id = conversation.id
        tag_span("conversation_id", conversation_id)

        # Serialize turns on an existing conversation. This endpoint persists
        # into the same conversation tables as chat, so without the guard two
        # concurrent submits with DIFFERENT message_ids to one conversation
        # both pass the per-turn request lock and stream two interleaved
        # assistant answers into the same thread. Regenerate is already
        # rejected for this endpoint above, and brand-new conversations cannot
        # yet have a concurrent turn.
        if not is_new_conversation:
            await _guard_conversation_turn_serialization(
                lifecycle=lifecycle,
                current_user=current_user,
                conversation_id=conversation_id,
                lock_ttl_sec=request_lock_ttl_sec,
            )

        _apply_user_setting_defaults(request, user_settings, include_model=False)

        set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)
        allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
            agent_db_id=getattr(sub_agent, "_db_agent_id", None),
            agent_name=sub_agent.name,
            requested_kb_ids=request.knowledge_bases,
            current_user=current_user,
        )
        if allowed_kb_ids is not None:
            set_knowledge_bases(allowed_kb_ids)
        if request.skills is not None:
            set_skills(request.skills)
        if request.artifacts is not None:
            set_artifacts(request.artifacts)

        # Prime the streaming middleware's per-tenant artifact-type cache.
        await prime_tenant_artifact_types_best_effort(current_user.tenant_name)

        try:
            prepared_run = await _prepare_agent_chat_run(
                request=request,
                current_user=current_user,
                agent=sub_agent,
                request_agent_id=subagent_id,
                agent_db_id=sub_agent_db_id,
                user_settings=user_settings,
                allowed_kb_ids=allowed_kb_ids,
                conversation=conversation,
                conversation_id=conversation_id,
                message_id=message_id,
                is_new_conversation=is_new_conversation,
                origin_type=origin_type,
                gather_label="direct_sub_agent",
                kb_failure_label="Direct sub-agent knowledge base search",
                context_refs_failure_label="Direct sub-agent context reference resolution",
                log_label="direct sub-agent",
            )
        except HTTPException as exc:
            # Mirror the chat path: a duplicate-part retry that loses the DB
            # insert race replays the already-accepted turn's terminal payload
            # instead of surfacing a raw 409.
            if not _is_duplicate_user_message_error(exc):
                raise
            existing_response = await _existing_chat_response_payload(conversation_id, message_id)
            if existing_response is None:
                raise
            response = await _existing_chat_turn_response(
                existing_response=existing_response,
                stream=request.stream,
                lock_lease=lifecycle.lock_lease,
            )
            lifecycle.hand_off()
            return response
        if tool_approval_policy_context is not None:
            prepared_run.request_context.tool_approval_policies = tool_approval_policy_context
        kwargs = _build_runtime_kwargs(
            request,
            # Pass through capability overrides so the
            # sub-agent body's overrides reach the runtime (mirrors chat).
            include_capability_overrides=True,
            include_llm_overrides=True,
        )
        _persisted_conversation_id = conversation_id

        lifecycle.runtime_call_id = _runtime_call_id(request, "subagent")
        await _ensure_runtime_call_id_available(lifecycle.runtime_call_id)
        if request.stream:
            lifecycle.run_id = await agent_chat_runtime.start_conversation_run(
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                user_id=current_user.auth0_user_id,
                agent_id=sub_agent_db_id,
                stream=True,
                origin_type=origin_type,
                client_call_id=request.call_id,
            )
            lifecycle.run_id = _require_stream_conversation_run(lifecycle.run_id, surface="Direct sub-agent")
        else:
            lifecycle.run_id = await agent_chat_runtime.start_conversation_run_best_effort(
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=lifecycle.runtime_call_id,
                user_id=current_user.auth0_user_id,
                agent_id=sub_agent_db_id,
                stream=False,
                origin_type=origin_type,
                client_call_id=request.call_id,
            )
        # Run row now exists — the in-flight-run query gates further submits,
        # so drop the conversation-turn lock for the next legitimate turn
        # instead of holding it for the run (mirrors the chat endpoint).
        await lifecycle.release_conversation_turn_lock()
        event_generator = sub_agent.execute_as_tool(
            message=prepared_run.agent_input,
            stream=request.stream,
            verbose=request.verbose,
            call_id=lifecycle.runtime_call_id,
            root_call_id=lifecycle.runtime_call_id,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=prepared_run.conversation_history,
            conversation_history_seq_map=prepared_run.conversation_history_seq_map,
            history_preloaded=True,
            initial_seq=prepared_run.initial_seq,
            request_context=prepared_run.request_context,
            **kwargs,
        )

        async def _build_direct_sub_agent_response(
            events: list[Any], _final_status: str, _error: dict[str, Any] | None
        ) -> dict[str, Any]:
            return {"events": events, "conversation_id": conversation_id, "message_id": message_id}

        return await _execute_prepared_run(
            lifecycle=lifecycle,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=current_user.auth0_user_id,
            tenant_name=current_user.tenant_name,
            agent_id=getattr(sub_agent, "_db_agent_id", None),
            stream=request.stream,
            surface="direct_sub_agent",
            event_generator=event_generator,
            schedule_memory=False,
            persist_error_on_failure=True,
            cancelled_message="Direct sub-agent request was cancelled.",
            build_non_stream_response=_build_direct_sub_agent_response,
            detached_description=f"detached direct sub-agent execution {conversation_id}",
        )
    except asyncio.CancelledError:
        await lifecycle.fail(
            status="cancelled",
            error_info={
                "error_type": "CancelledError",
                "error_message": "Direct sub-agent request was cancelled.",
            },
        )
        raise
    except HTTPException as http_exc:
        http_error_info = _error_info(http_exc, lifecycle.runtime_call_id)
        await lifecycle.fail(status="failed", error_info=http_error_info)
        # After hand-off the shielded run owns failure persistence; persisting
        # here too would write a duplicate error assistant message.
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=_http_exception_message(http_exc),
                error_info=http_error_info,
            )
        raise
    except Exception as e:
        internal_error_info = _error_info(e, lifecycle.runtime_call_id)
        logger.exception("Error running sub-agent")
        await lifecycle.fail(status="failed", error_info=internal_error_info)
        if _persisted_conversation_id and not lifecycle.handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
                error_info=internal_error_info,
            )
        raise HTTPException(status_code=500, detail="Internal error") from e
    finally:
        await lifecycle.release_lock_if_unhanded()


@router.post("/{id}/conversations/{conversation_id}/compress")
async def compress_conversation_history(
    id: str = Path(..., description="The agent ID"),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Compress (summarize) conversation history on-demand and stream the result.

    Loads full conversation from DB, applies chat-history compaction (system +
    persisted summary + recent N), persists the compact checkpoint to
    conversation metadata, and streams progress as SSE. The full
    conversation_parts timeline is left untouched.
    """
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
        required_access_level="editor",
    )
    background_job_id = manual_compression_job_id(
        tenant_id=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
        conversation_id=conversation_id,
    )
    compression_call_id = build_call_id("compress")

    async def compress_stream():
        call_id = compression_call_id
        ctx = ExecutionContext(call_id=call_id)
        compaction_task: asyncio.Task[dict[str, Any]] | None = None
        pre_compaction_failure_recorded = False
        try:
            agent = await get_agent_by_id(id)

            yield Event.start(
                call_id=call_id,
                name="Compress Conversation",
                role="tool",
                input={"conversation_id": conversation_id},
                metadata=EventMetadata(
                    icon="sparkles",
                    display_name="Summarizing conversation",
                    description="Compressing older messages while preserving recent context",
                ),
                seq=ctx.next_seq(),
            )

            from framework.agents.agent import Agent

            history_result = await Agent._rebuild_llm_history_from_parts(
                conversation_id,
                parent_call_id=None,
                include_seq_map=True,
            )
            message_dicts, seq_map = history_result

            yield Event.delta(
                call_id=call_id,
                content=f"Loaded {len(message_dicts)} messages from database...",
                seq=ctx.next_seq(),
            )

            memory_manager = ConversationMemoryManager(
                MemoryConfig.from_agent(agent),
                llm_service=agent.llm_service,
            )

            yield Event.delta(
                call_id=call_id,
                content=(
                    "Summarizing older chat history. You can keep working; "
                    "if this takes too long it will continue in the background."
                ),
                metadata=EventMetadata(content_type="text"),
                seq=ctx.next_seq(),
            )

            async def _run_compaction() -> dict[str, Any]:
                try:
                    pruned = await memory_manager.manage_conversation_history(
                        message_dicts,
                        conversation_id=conversation_id,
                        seq_map=seq_map,
                        persist_checkpoint=True,
                        # This is an explicit user action, so attempt compaction
                        # even below the automatic message-count threshold. Do not
                        # force a full rebuild: existing checkpoints should be
                        # reused and incrementally refreshed instead of turning a
                        # manual click into an expensive all-history LLM call.
                        summarize_even_if_under_limit=True,
                        allow_background_checkpoint_refresh=False,
                        force_refresh_summary=False,
                    )
                    checkpoint = await ConversationService.get_memory_checkpoint(conversation_id)
                    result = conversation_compression_result(
                        conversation_id=conversation_id,
                        original_message_count=len(message_dicts),
                        pruned=pruned,
                        checkpoint=checkpoint if isinstance(checkpoint, dict) else None,
                    )
                    result["background_job_id"] = background_job_id
                    result["background_job"] = manual_compression_job_payload(background_job_id)
                    await finish_manual_compression_job(background_job_id, result)
                    return result
                except asyncio.CancelledError as exc:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await fail_manual_compression_job(background_job_id, exc)
                    raise
                except Exception as exc:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await fail_manual_compression_job(background_job_id, exc)
                    raise

            compaction_task = fire_and_forget(
                _run_compaction(),
                description=f"manual conversation compression {conversation_id}",
            )

            deadline = asyncio.get_running_loop().time() + MANUAL_COMPRESSION_MAX_WAIT_SECONDS
            progress_count = 0
            compaction_result: dict[str, Any] | None = None
            while not compaction_task.done():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    compaction_result = await asyncio.wait_for(
                        asyncio.shield(compaction_task),
                        timeout=min(MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS, remaining),
                    )
                except asyncio.TimeoutError:
                    progress_count += 1
                    yield Event.delta(
                        call_id=call_id,
                        content={
                            "status": "running",
                            "message": "Still summarizing chat history...",
                            "elapsed_seconds": int(progress_count * MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS),
                        },
                        metadata=EventMetadata(content_type="json"),
                        seq=ctx.next_seq(),
                    )

            if compaction_result is None and compaction_task.done():
                compaction_result = compaction_task.result()

            if compaction_result is None:
                compaction_result = {
                    "conversation_id": conversation_id,
                    "status": "running_background",
                    "original_message_count": len(message_dicts),
                    "compressed_message_count": None,
                    "summary_created": False,
                    "summary_text": None,
                    "messages_dropped": None,
                    "checkpoint_persisted": False,
                    "checkpoint_covered_until_seq": None,
                    "checkpoint_updated_at": None,
                    "message": (
                        "Chat history summarization is still running in the background. "
                        "The compact summary will be used automatically once it is ready."
                    ),
                    "background_job_id": background_job_id,
                    "background_job": manual_compression_job_payload(background_job_id),
                }

            yield Event.delta(
                call_id=call_id,
                content=compaction_result,
                metadata=EventMetadata(content_type="json"),
                seq=ctx.next_seq(),
            )

            yield Event.end(
                call_id=call_id,
                result=compaction_result,
                metadata=EventMetadata(content_type="json"),
                seq=ctx.next_seq(),
            )

        except Exception as e:  # noqa: BLE001 — SSE generator must yield error event, not crash
            logger.error(f"Error compressing conversation {conversation_id}: {e}", exc_info=True)
            if compaction_task is None:
                await fail_manual_compression_job_best_effort(background_job_id, e)
                pre_compaction_failure_recorded = True
            yield Event.error(
                call_id=call_id,
                error_message=redact_text(str(e)),
                error_type=redact_text(type(e).__name__, max_chars=256),
                seq=ctx.next_seq(),
            )
        finally:
            if compaction_task is None and not pre_compaction_failure_recorded:
                await fail_manual_compression_job_best_effort(
                    background_job_id,
                    RuntimeError("Chat history summarization stream closed before background work started"),
                )

    manual_compression_job_prepared = False
    try:
        await prepare_manual_compression_job(
            job_id=background_job_id,
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
            conversation_id=conversation_id,
            agent_id=id,
        )
        manual_compression_job_prepared = True
        async with sse_slot_or_503(
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
            acquire=try_acquire_sse_slot,
            release=release_sse_slot,
        ) as sse_lease:
            response = create_sse_response(compress_stream(), cancel_on_disconnect=False)
            sse_lease.handed_off = True
            return response
    except asyncio.CancelledError as exc:
        if manual_compression_job_prepared:
            await fail_manual_compression_job_best_effort(background_job_id, exc)
        raise
    except Exception as exc:
        if manual_compression_job_prepared:
            await fail_manual_compression_job_best_effort(background_job_id, exc)
        raise
