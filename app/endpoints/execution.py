# pyright: reportArgumentType=false
"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import datetime, timezone
import re
from typing import Any, NamedTuple
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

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
    require_user_or_scoped_machine_principal,
)
from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from app.endpoints.shared import (
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    BaseAgentRequest,
    SubAgentCallRequest,
    ToolCallRequest,
    _inject_memory_reminders,
    _resolve_agent_db_id,
    collect_events_to_json,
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
)
from framework.database.base import AGENT_TEXT_PART_TYPE, CONVERSATION_RUN_TERMINAL_STATUSES, ConversationData
from framework.database.connection import get_database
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
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.knowledge.search_models import SearchParams
from framework.llm.model_registry import normalize_supported_model_id
from framework.memory.sleep_time import schedule_memory_creation
from framework.models.executable import USER_INTERACTION_EVENT_TYPES, Event, EventMetadata, EventType, ExecutionContext
from framework.observability.tracing import tag_span
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.context_aggregation import build_llm_input_with_context_tags, build_turn_input_artifact
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    build_registered_prompt_blocks,
    dynamic_prompt_block_overrides,
    filter_db_prompt_blocks_for_agent,
    load_db_prompt_blocks,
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
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_chat_runtime import consume_agent_chat_stream
from framework.services.conversation_service import SYSTEM_CHAT_ORIGIN_TYPE, ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handlers import HANDLER_COMPLETE_EXECUTION_PART
from framework.services.outbox_service import enqueue_outbox
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.tools.result_serialization import tool_result_to_jsonable
from framework.utils.async_tasks import fire_and_forget

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_call_id,
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_continuation_ids,
)
from framework.utils.request_dedup import (
    get_request_lock_owner_token,
    release_request_lock,
    try_acquire_request_lock,
)
from framework.utils.sse import (
    DEFAULT_SSE_CONNECTION_TIMEOUT,
    create_sse_response,
    release_sse_slot,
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
_USER_INTERACTION_EVENT_TYPE_VALUES = {event_type.value for event_type in USER_INTERACTION_EVENT_TYPES}
_CALL_ID_MAX_LENGTH = 200
_CALL_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]+$")
_DEFAULT_CONVERSATION_TITLE = "New Conversation"
MANUAL_COMPRESSION_PROGRESS_INTERVAL_SECONDS = 5.0
MANUAL_COMPRESSION_MAX_WAIT_SECONDS = 45.0


async def _with_timeout(coro, timeout_sec: float, default, label: str):
    """Run a coroutine with a timeout, returning *default* on expiry."""
    try:
        return await asyncio.wait_for(coro, timeout=timeout_sec)
    except asyncio.TimeoutError:
        logger.warning(f"Pre-LLM gather task '{label}' timed out after {timeout_sec:.1f}s — proceeding without it")
        return default


async def _cancel_and_drain_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancel started tasks and observe their results before the caller exits."""
    if not tasks:
        return
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _load_prompt_configs_or_cancel(user_id: str, started_tasks: list[asyncio.Task[Any]]) -> Any:
    try:
        return await _with_timeout(
            _load_prompt_configs(user_id),
            _GATHER_TIMEOUT_PROMPT_CONFIGS,
            {},
            "prompt_configs",
        )
    except (asyncio.CancelledError, Exception):
        await _cancel_and_drain_tasks(started_tasks)
        raise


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


async def _build_sub_agent_prompt_block_sources(
    parent_agent: Any,
    *,
    prompt_configs: Any,
    db_prompt_blocks: list[dict[str, Any]] | None = None,
) -> list[tuple[Any, str, Any]]:
    sub_agents = await _load_child_sub_agents(parent_agent)
    if not sub_agents:
        return []

    tasks = [
        asyncio.create_task(
            _build_prompt_block_sources_for_agent(
                sub_agent,
                prompt_configs=prompt_configs,
                preload_only=False,
                label=f"sub_agent_prompt_blocks:{sub_agent.name}",
                db_prompt_blocks=db_prompt_blocks,
            )
        )
        for sub_agent_id, sub_agent in sub_agents
    ]
    results = await asyncio.gather(*tasks)
    return [
        (sub_agent, sub_agent_id, snapshot)
        for (sub_agent_id, sub_agent), (snapshot, _db_prompt_blocks) in zip(sub_agents, results, strict=False)
    ]


async def _init_authenticated_request(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str,
) -> tuple[dict[str, Any], Any]:
    """Common request init: set tool context, load user settings + agent in parallel.

    Returns (user_settings, agent).
    """
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings, agent = await asyncio.gather(
        _load_user_settings(current_user.auth0_user_id),
        get_agent_by_id(agent_id),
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


async def _persist_user_message(
    *,
    conversation_id: str,
    message_id: str,
    content: str,
    seq: int,
    log_label: str,
    enrichment_data: dict[str, Any] | None = None,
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
        if turn_input is not None:
            add_message_kwargs["turn_input"] = turn_input

        await ConversationService.add_user_message_part(**add_message_kwargs)

        if attachment_ids:
            from framework.attachments import link_attachment_to_part

            async def _link_all():
                results = await asyncio.gather(
                    *(
                        link_attachment_to_part(fid, message_id, conversation_id=conversation_id)
                        for fid in attachment_ids
                    ),
                    return_exceptions=True,
                )
                for fid, result in zip(attachment_ids, results, strict=True):
                    if isinstance(result, Exception):
                        logger.error(f"Failed to link attachment file_id={fid} to message_id={message_id}: {result}")
                    elif result is False:
                        logger.error(
                            f"Attachment not found during link: file_id={fid} message_id={message_id} "
                            f"conversation_id={conversation_id}"
                        )

            fire_and_forget(_link_all(), description="link attachments to user message")
    except IntegrityError as e:
        logger.info(
            f"Duplicate user message part conversation_id={conversation_id} message_id={message_id}; "
            "treating request as already processed"
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Message has already been processed. Reconnect to "
                f"/api/v1/conversations/{conversation_id}/stream or fetch conversation history."
            ),
        ) from e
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
    turn_input: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
) -> int:
    """Reserve sequence range and persist the user message + link attachments.

    Both the seq reservation and the DB write are awaited to guarantee the
    message is persisted before the agent starts processing.
    """
    initial_seq = await ConversationService.reserve_seq_block(conversation_id) if conversation_id else 0

    if conversation_id and message_id:
        await _persist_user_message(
            conversation_id=conversation_id,
            message_id=message_id,
            content=content,
            seq=initial_seq,
            log_label=log_label,
            enrichment_data=enrichment_data,
            turn_input=turn_input,
            attachment_ids=attachment_ids,
        )
        initial_seq += 1

    return initial_seq


def _build_persisted_turn_input(
    content: Any,
    *,
    request_context: dict[str, Any],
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

    for field in ("voice", "style"):
        value = getattr(request, field, None)
        if value is not None:
            kwargs[field] = value

    return kwargs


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
        normalized = requested_call_id.strip()
        if normalized:
            if len(normalized) > _CALL_ID_MAX_LENGTH:
                raise HTTPException(
                    status_code=422, detail=f"call_id must be {_CALL_ID_MAX_LENGTH} characters or fewer"
                )
            if not _CALL_ID_PATTERN.fullmatch(normalized):
                raise HTTPException(
                    status_code=422,
                    detail="call_id may only contain letters, numbers, underscores, hyphens, periods, and colons",
                )
    return build_call_id(prefix)


async def _ensure_runtime_call_id_available(call_id: str) -> None:
    if await is_call_active(call_id):
        raise HTTPException(status_code=409, detail=f"Active call_id already exists: {call_id}")


def _effective_enable_query_rewrite(request: Any) -> bool:
    retrieval_options = getattr(request, "retrieval_options", None)
    if retrieval_options and retrieval_options.enable_query_rewrite is not None:
        return retrieval_options.enable_query_rewrite
    return bool(getattr(request, "enable_query_rewrite", False))


def _build_retrieval_search_params(
    request: Any,
    *,
    conversation_history: list[dict[str, Any]] | None = None,
) -> SearchParams:
    retrieval_options = getattr(request, "retrieval_options", None)
    if retrieval_options:
        return retrieval_options.to_search_params(
            query=request.message,
            default_top_k=DEFAULT_RETRIEVAL_TOP_K,
            default_search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
            default_similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
            fallback_enable_query_rewrite=getattr(request, "enable_query_rewrite", False),
            conversation_history=conversation_history,
        )

    return SearchParams(
        query=request.message,
        top_k=DEFAULT_RETRIEVAL_TOP_K,
        search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
        similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
        enable_query_rewrite=_effective_enable_query_rewrite(request),
        conversation_history=conversation_history,
    )


async def _resolve_context_refs_best_effort(
    context_refs: Any,
    *,
    failure_label: str,
) -> list[dict[str, Any]]:
    try:
        if not context_refs:
            return []
        return await resolve_entities(context_refs)
    except Exception as e:  # noqa: BLE001 — non-fatal; entity resolution can fail for many reasons
        logger.warning(f"{failure_label} failed (non-fatal): {e}")
        return []


async def _search_knowledge_bases_best_effort(
    request: BaseAgentRequest,
    allowed_kb_ids: list[str] | None,
    *,
    conversation_history_for_rewrite: list[dict[str, Any]] | None,
    failure_label: str,
) -> dict[str, Any] | None:
    if not allowed_kb_ids:
        return None
    try:
        search_params = _build_retrieval_search_params(
            request,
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
            return search_result
    except HTTPException:
        # Surface user-facing errors verbatim (e.g. the 409 raised by
        # `raise_if_any_website_requires_refresh` when a website KB needs a
        # recrawl). The explicit re-raise keeps the broad `except Exception`
        # below from swallowing the 409 as a non-fatal warning.
        raise
    except Exception as e:  # noqa: BLE001 — non-fatal; vector DB can raise varied errors
        logger.warning(f"{failure_label} failed (non-fatal): {e}")
    return None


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


def _is_system_chat_origin(origin_type: str | None) -> bool:
    return origin_type == SYSTEM_CHAT_ORIGIN_TYPE


def _conversation_needs_auto_title(conversation: Any) -> bool:
    title = getattr(conversation, "title", None)
    if title is None:
        return True
    if not isinstance(title, str):
        return False
    normalized = title.strip()
    return not normalized or normalized == _DEFAULT_CONVERSATION_TITLE


def _require_conversation_agent_scope(conversation: Any, expected_agent_id: str, *, surface: str) -> None:
    """Reject continuations/dedup hits that point at a different agent's thread."""
    actual_agent_id = getattr(conversation, "agent_id", None)
    if actual_agent_id is None:
        return
    if str(actual_agent_id) != str(expected_agent_id):
        raise HTTPException(
            status_code=409,
            detail=f"{surface} conversation belongs to a different agent.",
        )


class ConversationResolveResult(NamedTuple):
    was_created: bool
    conversation: ConversationData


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
        existing = await ConversationService.get_conversation(requested_conversation_id)
        if existing is None:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation {requested_conversation_id} not found.",
            )
        await require_conversation_access(
            requested_conversation_id,
            current_user.auth0_user_id,
            required_access_level="editor",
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
    parts = await ConversationService.get_conversation_parts(conversation_id)
    assistant_parts = [
        part
        for part in sorted(parts, key=lambda p: p.seq)
        if part.part_type == AGENT_TEXT_PART_TYPE and part.root_call_id == root_call_id
    ]
    assistant_message = "\n\n".join((part.content or "").strip() for part in assistant_parts if part.content).strip()
    if not assistant_message:
        return {}
    return {
        "assistant_message": assistant_message,
        "assistant_part_id": assistant_parts[-1].id if assistant_parts else None,
    }


async def _chat_response_payload(
    *,
    events: list[dict[str, Any]],
    conversation_id: str,
    message_id: str,
    root_call_id: str | None,
) -> dict[str, Any]:
    return {
        "events": events,
        "conversation_id": conversation_id,
        "message_id": message_id,
        **(await _agent_text_response_payload(conversation_id, root_call_id)),
    }


async def _existing_chat_response_payload(conversation_id: str, message_id: str) -> dict[str, Any] | None:
    existing_part = await ConversationService.get_conversation_part(message_id)
    if existing_part is None or existing_part.conversation_id != conversation_id:
        return None

    runs = await ConversationService.list_runs(conversation_id, message_id=message_id, limit=1)
    run = runs[0] if runs else None
    run_status = run.status if run else "running"
    root_call_id = run.root_call_id if run else None
    return {
        "events": [],
        "conversation_id": conversation_id,
        "message_id": message_id,
        "already_processed": True,
        "in_progress": run_status not in CONVERSATION_RUN_TERMINAL_STATUSES,
        "run_status": run_status,
        **(await _agent_text_response_payload(conversation_id, root_call_id)),
        **({"error": run.error_info} if run and run.error_info else {}),
    }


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


async def _persist_error_assistant_message(
    conversation_id: str,
    error_type: str,
    error_message: str,
) -> None:
    """Persist an error assistant message so it survives page refresh."""
    safe_error_type = redact_text(error_type, max_chars=256)
    safe_error_message = redact_text(error_message)
    try:
        error_seq = await ConversationService.reserve_seq_block(conversation_id, block_size=1)
        await ExecutionService.record_agent_text_segment(
            conversation_id=conversation_id,
            call_id=f"err_{uuid.uuid4().hex[:12]}",
            parent_call_id=None,
            root_call_id=None,
            content="**Error**: Something went wrong while processing your request.",
            seq=error_seq,
            extra_metadata={
                "is_error": True,
                "error_type": safe_error_type,
                "error_message": safe_error_message,
            },
        )
    except Exception as e:  # noqa: BLE001 — must not mask original endpoint failure
        logger.error(f"Failed to persist error for conversation_id={conversation_id}: {e}")


def _conversation_run_marker_id(run_id: str, suffix: str) -> str:
    return f"cm_{suffix}_{run_id}"


def _conversation_interaction_marker_id(conversation_id: str, kind: str, request_id: str) -> str:
    key = f"{conversation_id}:{kind}:{request_id}"
    return f"cm_{kind}_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


def _event_type_value(event: Any) -> str | None:
    if isinstance(event, Event):
        raw_type = event.type.value if isinstance(event.type, EventType) else event.type
        return raw_type if isinstance(raw_type, str) else None
    if isinstance(event, dict):
        raw_type = event.get("type")
        return raw_type if isinstance(raw_type, str) else None
    return None


def _event_content(event: Any) -> Any:
    if isinstance(event, Event):
        return event.content
    if isinstance(event, dict):
        return event.get("content")
    return None


def _event_call_ids(event: Any) -> tuple[str | None, str | None, str | None]:
    if isinstance(event, Event):
        return event.call_id, event.parent_call_id, event.root_call_id
    if isinstance(event, dict):
        return event.get("call_id"), event.get("parent_call_id"), event.get("root_call_id")
    return None, None, None


def _extract_event_request_id(event: Any) -> str | None:
    content = _event_content(event)
    if not isinstance(content, dict):
        return None
    raw_id = content.get("id") or content.get("request_id")
    return raw_id if isinstance(raw_id, str) and raw_id else None


def _error_info_from_event(event: Any) -> dict[str, Any]:
    content = _event_content(event)
    if isinstance(content, dict):
        error_type = content.get("error_type") or "ExecutionError"
        if "error_message" in content and content.get("error_message") is not None:
            error_message = content["error_message"]
        elif "message" in content and content.get("message") is not None:
            error_message = content["message"]
        else:
            error_message = str(content)
    else:
        error_type = "ExecutionError"
        error_message = str(content) if content is not None else "Execution failed"
    call_id, parent_call_id, root_call_id = _event_call_ids(event)
    return {
        "error_type": redact_text(str(error_type), max_chars=256),
        "error_message": redact_text(str(error_message)),
        "call_id": call_id,
        "parent_call_id": parent_call_id,
        "root_call_id": root_call_id,
    }


def _is_root_error_event(event: Any, root_call_id: str | None) -> bool:
    if _event_type_value(event) != EventType.ERROR.value:
        return False
    call_id, _, event_root_call_id = _event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    return bool(call_id and effective_root_call_id and call_id == effective_root_call_id)


def _error_info_from_end_result(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict) or "error_message" not in result:
        return None
    if "error_type" not in result and result.get("success") is not False:
        return None
    return {
        "error_type": redact_text(str(result.get("error_type") or "ToolError"), max_chars=256),
        "error_message": redact_text(str(result["error_message"])),
    }


def _root_end_error_info(event: Any, root_call_id: str | None) -> dict[str, Any] | None:
    if _event_type_value(event) != EventType.END.value:
        return None
    call_id, _, event_root_call_id = _event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    if not (call_id and effective_root_call_id and call_id == effective_root_call_id):
        return None
    content = _event_content(event)
    if not isinstance(content, dict):
        return None
    result = content.get("result")
    error_info = _error_info_from_end_result(result)
    if error_info is None:
        return None
    return {
        **error_info,
        "call_id": call_id,
        "root_call_id": effective_root_call_id,
    }


def _derive_run_status_from_events(
    events: list[dict[str, Any]],
    *,
    root_call_id: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    for event in reversed(events):
        if _is_root_error_event(event, root_call_id):
            error_info = _error_info_from_event(event)
            if error_info.get("error_type") == "OperationCancelled":
                return "cancelled", error_info
            return "failed", error_info
        if end_error_info := _root_end_error_info(event, root_call_id):
            return "failed", end_error_info
    return "completed", None


async def _start_conversation_run_best_effort(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str | None,
    agent_id: str,
    stream: bool,
    origin_type: str,
    client_call_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Persist root run + active marker without blocking chat on marker failures."""
    try:
        run = await ConversationService.create_run(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=user_id,
            status="running",
            metadata={
                "agent_id": agent_id,
                "stream": stream,
                "origin_type": origin_type,
                **({"client_call_id": client_call_id} if client_call_id else {}),
            },
        )
    except Exception as e:  # noqa: BLE001 — status persistence is observational
        logger.warning(
            f"Failed to create conversation run for conversation_id={conversation_id} root_call_id={root_call_id}: {e}"
        )
        return None, None

    marker_id = _conversation_run_marker_id(run.id, "run")
    try:
        await ConversationService.create_marker(
            conversation_id=conversation_id,
            user_id=user_id,
            kind="in_progress",
            source_type="conversation_run",
            source_id=run.id,
            severity="info",
            value={
                "run_id": run.id,
                "root_call_id": root_call_id,
                **({"client_call_id": client_call_id} if client_call_id else {}),
                "message_id": message_id,
                "agent_id": agent_id,
            },
            marker_id=marker_id,
        )
    except Exception as e:  # noqa: BLE001 — run row is the source of truth
        logger.warning(f"Failed to create in_progress marker for conversation run {run.id}: {e}")
        marker_id = None
    return run.id, marker_id


async def _finish_conversation_run_best_effort(
    *,
    run_id: str | None,
    in_progress_marker_id: str | None,
    conversation_id: str,
    user_id: str | None,
    status: str,
    error_info: dict[str, Any] | None = None,
) -> None:
    """Finalize the root run and resolve/projection markers."""
    if run_id is None:
        return
    try:
        await ConversationService.update_run(run_id, status=status, error_info=error_info)
    except Exception as e:  # noqa: BLE001 — must not mask the agent response
        logger.warning(f"Failed to update conversation run {run_id} to {status}: {e}")

    if in_progress_marker_id is not None:
        try:
            await ConversationService.resolve_marker(in_progress_marker_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Failed to resolve in_progress marker {in_progress_marker_id}: {e}")

    if status not in {"failed", "cancelled"}:
        return

    try:
        await ConversationService.create_marker(
            conversation_id=conversation_id,
            user_id=user_id,
            kind=status,
            source_type="conversation_run",
            source_id=run_id,
            severity="error" if status == "failed" else "warning",
            value={
                "run_id": run_id,
                "error_info": error_info or {},
            },
            marker_id=_conversation_run_marker_id(run_id, status),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to create {status} marker for conversation run {run_id}: {e}")


async def _record_conversation_run_event_markers(
    *,
    event: Any,
    conversation_id: str,
    user_id: str | None,
    run_id: str | None,
) -> None:
    """Project interaction events into markers for future inbox filters."""
    event_type = _event_type_value(event)
    if event_type not in _USER_INTERACTION_EVENT_TYPE_VALUES:
        return

    request_id = _extract_event_request_id(event)
    if not request_id:
        return

    if event_type in {EventType.APPROVAL_REQUIRED.value, EventType.QUESTION_REQUIRED.value}:
        kind = "needs_approval" if event_type == EventType.APPROVAL_REQUIRED.value else "needs_reply"
        source_type = "approval_request" if kind == "needs_approval" else "question_request"
        call_id, parent_call_id, root_call_id = _event_call_ids(event)
        try:
            await ConversationService.create_marker(
                conversation_id=conversation_id,
                user_id=user_id,
                kind=kind,
                source_type=source_type,
                source_id=request_id,
                severity="warning" if kind == "needs_approval" else "info",
                value={
                    "request_id": request_id,
                    "run_id": run_id,
                    "call_id": call_id,
                    "parent_call_id": parent_call_id,
                    "root_call_id": root_call_id,
                },
                marker_id=_conversation_interaction_marker_id(conversation_id, kind, request_id),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Failed to create {kind} marker for request {request_id}: {e}")
        if run_id is not None:
            with contextlib.suppress(Exception):
                await ConversationService.update_run(run_id, status="waiting_for_user")
        return

    kind = "needs_approval" if event_type.startswith("approval_") else "needs_reply"
    marker_id = _conversation_interaction_marker_id(conversation_id, kind, request_id)
    try:
        await ConversationService.resolve_marker(marker_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to resolve {kind} marker {marker_id}: {e}")
    if run_id is not None:
        with contextlib.suppress(Exception):
            await ConversationService.update_run(run_id, status="running")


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

    Progress signal:

    * "Progress" is the run emitting a new event. The single per-
      ``root_call_id`` chokepoint every detached-run event already flows
      through is the ``async for event`` loop in
      ``_consume_detached_chat_stream``; that loop stamps
      ``note_progress()`` (one event-loop-clock store, no I/O, no DB, no
      lock — not the per-delta persistence overhead a prior audit removed).
      The watchdog only *reads* that timestamp on a coarse poll, so there is
      no per-event watchdog work and nothing on the event-emission hot path
      beyond the single timestamp store.

    Inactivity (detached only):

    * While there is no subscriber the watchdog polls on a coarse interval
      and cancels the still-active run once it has emitted no event for
      ``DETACHED_RUN_IDLE_CANCEL_SECONDS`` continuous seconds. A detached run
      that keeps emitting survives indefinitely under this check — there is
      no duration cap from it.
    * Registration arms the inactivity poll with the registration time as
      the initial progress mark, which covers the "never attached, never
      emitted" case. A subscriber attaching disarms the poll; the last
      detach re-arms it with a fresh progress mark so a just-detached run
      gets a full inactivity window.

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
    neither the inactivity poll nor the ceiling task.
    """

    _POLL_DIVISOR = 4
    _MIN_POLL_SECONDS = 0.01
    _MAX_POLL_SECONDS = 15.0

    def __init__(self, root_call_id: str, idle_seconds: float, hard_ceiling_seconds: float) -> None:
        self._root_call_id = root_call_id
        self._idle_seconds = idle_seconds
        self._hard_ceiling_seconds = hard_ceiling_seconds
        self._subscribers = 0
        self._idle_task: asyncio.Task[None] | None = None
        self._ceiling_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._finished = False
        self._last_progress_at = self._now()

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def note_progress(self) -> None:
        """Mark that the run emitted an event (called per event, O(1), no I/O).

        A single event-loop-clock store on the chokepoint events already
        flow through; the inactivity poll reads it on a coarse interval.
        """
        self._last_progress_at = self._now()

    async def arm(self) -> None:
        """Arm the inactivity poll and the independent hard ceiling.

        Called once at registration (no subscriber yet); the registration
        time is the initial progress mark, covering the "never attached,
        never emitted" case.
        """
        async with self._lock:
            if self._finished:
                return
            self._last_progress_at = self._now()
            if self._subscribers == 0 and self._idle_task is None:
                self._idle_task = asyncio.create_task(self._inactivity_poll())
            if self._ceiling_task is None:
                self._ceiling_task = asyncio.create_task(self._hard_ceiling())

    async def attach(self) -> None:
        """Record a subscriber and disarm the inactivity poll.

        The hard ceiling is independent of subscriber state and stays armed.
        """
        async with self._lock:
            self._subscribers += 1
            if self._subscribers == 1:
                await self._disarm_idle_locked()

    async def detach(self) -> None:
        """Drop a subscriber and re-arm the inactivity poll once none remain.

        The poll re-arms with a fresh progress mark so a just-detached run
        gets a full inactivity window before it can be cancelled.
        """
        async with self._lock:
            if self._subscribers == 0:
                return
            self._subscribers -= 1
            if self._subscribers == 0 and not self._finished:
                self._last_progress_at = self._now()
                self._idle_task = asyncio.create_task(self._inactivity_poll())

    async def finish(self) -> None:
        """Stop governing: the run reached a terminal state on its own."""
        async with self._lock:
            self._finished = True
            await self._disarm_idle_locked()
            ceiling = self._ceiling_task
            self._ceiling_task = None
            await self._cancel_task(ceiling)

    async def _disarm_idle_locked(self) -> None:
        task = self._idle_task
        self._idle_task = None
        await self._cancel_task(task)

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

    async def _cancel_active(self, reason: str) -> None:
        if not await is_call_active(self._root_call_id):
            return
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

    async def _inactivity_poll(self) -> None:
        try:
            interval = self._poll_interval()
            while True:
                await asyncio.sleep(interval)
                idle_for = self._now() - self._last_progress_at
                if idle_for >= self._idle_seconds:
                    await self._cancel_active(
                        f"no progress for {idle_for:.0f}s while detached (idle window {self._idle_seconds:.0f}s)"
                    )
                    return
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


# Active idle watchdogs keyed by ``root_call_id`` (why a single shared
# registry: see ``_DetachedRunIdleWatchdog``).
# These module globals are process-local (process-global only within one API
# worker). Multi-worker deployments keep independent subscriber counts/watchdogs,
# so idle-cancel coordination remains best-effort per worker.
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


async def detached_run_subscriber_attached(root_call_id: str) -> _DetachedRunIdleWatchdog | None:
    """Mark a subscriber attached for a detached run (relay or recovery stream)."""
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        watchdog = _DETACHED_RUN_IDLE_WATCHDOGS.get(root_call_id)
    if watchdog is not None:
        await watchdog.attach()
    return watchdog


async def detached_run_subscriber_detached(root_call_id: str) -> None:
    """Mark a subscriber detached for a detached run (relay or recovery stream)."""
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        watchdog = _DETACHED_RUN_IDLE_WATCHDOGS.get(root_call_id)
    if watchdog is not None:
        await watchdog.detach()


async def _get_detached_run_watchdog(root_call_id: str) -> _DetachedRunIdleWatchdog | None:
    """Resolve the watchdog once so the event loop can stamp progress lock-free.

    The consume loop calls this a single time before iterating; per-event it
    then calls the lock-free ``note_progress()`` on the returned reference,
    keeping the registry lock off the event-emission path.
    """
    async with _DETACHED_RUN_IDLE_WATCHDOGS_LOCK:
        return _DETACHED_RUN_IDLE_WATCHDOGS.get(root_call_id)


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
        if self._root_call_id is not None:
            await detached_run_subscriber_attached(self._root_call_id)
        try:
            while True:
                if self._closed and self._queue.empty():
                    return
                item = await self._queue.get()
                if item is self._DONE:
                    return
                yield item
        finally:
            if self._root_call_id is not None:
                await detached_run_subscriber_detached(self._root_call_id)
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
                    error_info = _error_info_from_end_result(final_result)
                    await record_completion(
                        result=final_result,
                        error_info=error_info,
                        status="failed" if error_info else "completed",
                        seq=event.seq,
                    )
                elif event.type == EventType.ERROR:
                    error_info = _error_info_from_event(event)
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
    request_lock_acquired: bool,
    request_lock_key: tuple[str, str] | None,
    request_lock_owner_token: str | None,
    conversation_run_id: str | None,
    in_progress_marker_id: str | None,
    schedule_memory: bool = True,
) -> None:
    """Consume an agent run independently from the browser's SSE connection."""
    watchdog = await _get_detached_run_watchdog(root_call_id)
    await consume_agent_chat_stream(
        event_generator=event_generator,
        sink=relay,
        conversation_id=conversation_id,
        user_id=user_id,
        tenant_name=tenant_name,
        agent_id=agent_id,
        root_call_id=root_call_id,
        request_lock_acquired=request_lock_acquired,
        request_lock_key=request_lock_key,
        request_lock_owner_token=request_lock_owner_token,
        conversation_run_id=conversation_run_id,
        in_progress_marker_id=in_progress_marker_id,
        schedule_memory=schedule_memory,
        watchdog=watchdog,
        finish_watchdog=lambda: _finish_detached_run_watchdog(root_call_id),
        error_event_factory=_detached_stream_error_payload,
        finish_run_func=_finish_conversation_run_best_effort,
        release_lock_func=release_request_lock,
        schedule_memory_func=schedule_memory_creation,
        record_markers_func=_record_conversation_run_event_markers,
    )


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
):
    """Execute an agent with the given message (tenant-scoped, user or machine auth).

    User tokens propagate to downstream tools; machine principals run
    with tenant/user context only and use internal proxy auth where
    supported.
    """
    _persisted_conversation_id: str | None = None
    _execution_handed_off = False
    _request_lock_acquired = False
    _request_lock_key: tuple[str, str] | None = None
    _request_lock_owner_token: str | None = None
    _conversation_run_id: str | None = None
    _in_progress_marker_id: str | None = None
    _conversation_run_finalized = False
    _sse_slot_acquired = False
    try:
        require_user_or_scoped_machine_principal(
            current_user,
            required_scope=MACHINE_AGENT_CHAT_SCOPE,
            detail="Machine token is missing required scope for agent chat execution.",
        )
        # Dedup lock first — reject duplicates before any expensive DB work.
        # New-thread requests (no continuation token) skip the lock: there is
        # nothing to key off, and origin-based dedup catches the same-origin
        # retry case once the conversation row is resolved below.
        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30
        if requested_conversation_id is not None:
            _request_lock_acquired = await try_acquire_request_lock(
                tenant_id=current_user.tenant_name,
                conversation_id=requested_conversation_id,
                message_id=message_id,
                ttl_sec=request_lock_ttl_sec,
            )
            if not _request_lock_acquired:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Duplicate request: a previous chat submission with this "
                        "conversation_id and message_id is still processing. Wait "
                        "for it to complete or fetch the conversation state via "
                        "GET /api/v1/conversations/{conversation_id}/stream."
                    ),
                )
            _request_lock_key = (requested_conversation_id, message_id)
            _request_lock_owner_token = get_request_lock_owner_token(
                tenant_id=current_user.tenant_name,
                conversation_id=requested_conversation_id,
                message_id=message_id,
            )

        if request.stream:
            if not await try_acquire_sse_slot(
                tenant_id=current_user.tenant_name,
                user_id=current_user.auth0_user_id,
            ):
                raise HTTPException(status_code=503, detail="Server at streaming capacity")
            _sse_slot_acquired = True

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

        allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
            db=await get_database() if request.knowledge_bases else None,
            agent_db_id=agent._db_agent_id,
            agent_name=agent.name,
            requested_kb_ids=request.knowledge_bases,
            current_user=current_user,
        )

        # Per-call allowlist — narrows the catalog rendering.
        if request.skills is not None:
            set_skills(request.skills)
        if request.artifacts is not None:
            set_artifacts(request.artifacts)
        if allowed_kb_ids is not None:
            set_knowledge_bases(allowed_kb_ids)

        # Prime per-tenant artifact-type cache so streaming middleware
        # buffers tenant-created XML tags. Defaults stay available on failure.
        await prime_tenant_artifact_types_best_effort(current_user.tenant_name)

        # Parallel pre-LLM setup — history, attachments, entities, KB search,
        # and dynamic blocks are all independent. The conversation row is
        # resolved up-front because everything downstream needs its id.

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
        if not request.stream and not request.regenerate_after_user_part_id:
            existing_response = await _existing_chat_response_payload(conversation_id, message_id)
            if existing_response is not None:
                if _request_lock_acquired and _request_lock_key is not None:
                    await release_request_lock(
                        current_user.tenant_name,
                        _request_lock_key[0],
                        _request_lock_key[1],
                        owner_token=_request_lock_owner_token,
                    )
                    _request_lock_acquired = False
                _execution_handed_off = True
                return existing_response

        async def _rebuild_history():
            """Rebuild history; handle regenerate-replaced-at cascades.

            Uses the memory checkpoint to window the parts query: only
            parts newer than ``covered_until_seq`` load, with the
            checkpoint summary prepended. Extracts Responses-API
            ``last_response_id`` from conversation metadata so
            Agent._do() can seed ResponseChainManager without a second
            DB round-trip.

            When ``request.regenerate_after_user_part_id`` is set, the
            target user message and every part at or above its seq are
            cascade-marked as replaced before history is rebuilt, and
            the LLM memory checkpoint is invalidated when it covers the
            replaced range. Active-view readers filter ``replaced_at IS
            NULL`` so the rebuilt history reflects only the surviving
            turns.
            """
            is_new = is_new_conversation
            checkpoint_invalidated = False
            if request.regenerate_after_user_part_id:
                if is_new:
                    raise HTTPException(
                        status_code=404,
                        detail="Cannot regenerate in a new conversation: the target user message does not exist.",
                    )
                target_part = await ConversationService.get_conversation_part(
                    request.regenerate_after_user_part_id,
                )
                if target_part is None or target_part.conversation_id != conversation_id:
                    raise HTTPException(
                        status_code=404,
                        detail=(f"Regenerate target part not found: {request.regenerate_after_user_part_id}"),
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

                # Flip the cancel token on any in-flight run for this
                # conversation BEFORE we cascade-mark its rows replaced,
                # so the prior turn's tools stop firing side effects and
                # its assistant text stops streaming into rows the cascade
                # is about to mark replaced_at.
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
                # The per-conversation request lock keys on (conversation_id,
                # message_id), so two regenerates on the same conversation
                # with different message_ids run in parallel. Both can pass
                # the ``replaced_at is not None`` check above; only the
                # winner of the cascade UPDATE actually marks rows. The
                # loser sees ``replaced_count == 0`` and must bail before
                # persisting a new turn under the now-superseded ancestor.
                if replaced_count == 0:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Regenerate target was concurrently replaced by another request; "
                            "reload the conversation and retry."
                        ),
                    )

                checkpoint_raw = conversation.metadata.get(
                    ConversationService.MEMORY_CHECKPOINT_METADATA_KEY,
                )
                covered_until = checkpoint_raw.get("covered_until_seq") if isinstance(checkpoint_raw, dict) else None
                if isinstance(covered_until, int) and target_part.seq <= covered_until:
                    await ConversationService.invalidate_memory_checkpoint(conversation_id)
                    checkpoint_invalidated = True

            preloaded_last_response: tuple[str, str] | None = None
            conversation_origin_type = origin_type
            if conversation is not None:
                conv_meta = getattr(conversation, "metadata", None) or {}
                conversation_origin_type = getattr(conversation, "origin_type", None) or origin_type
                # On the regenerate path, ``invalidate_memory_checkpoint``
                # may have just rewritten ``conversations.metadata``, so
                # the local conversation row holds stale data. The cached
                # ``LAST_RESPONSE_ID_METADATA_KEY`` can also point at a
                # response_id whose turn was just cascade-replaced —
                # seeding ResponseChainManager from it would chain a new
                # LLM call off superseded context. Skip the preload here
                # and let Agent._do() resolve the chain fresh. The
                # ``conversation_origin_type`` read above is unaffected:
                # origin is fixed at conversation creation and is not mutated
                # by regenerate.
                if not request.regenerate_after_user_part_id:
                    raw_state = conv_meta.get(ConversationService.LAST_RESPONSE_ID_METADATA_KEY)
                    deserialized = ConversationService._deserialize_last_response_state(raw_state)
                    if deserialized is not None:
                        preloaded_last_response = deserialized

            if not is_new:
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
                        user_timezone=getattr(request, "client_timezone", None),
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
                        f"Skipping canonical history for conversation {conversation_id!r} "
                        f"due to integrity validation: {e}"
                    )
            return [], None, preloaded_last_response, conversation_origin_type

        defer_kb_search_until_history = bool(allowed_kb_ids and _effective_enable_query_rewrite(request))
        history_task = asyncio.create_task(_rebuild_history())

        async def _search_kb_with_authorized_history():
            """Start KB search as soon as access-checked history is available."""
            conversation_history, _, _, _ = await asyncio.shield(history_task)
            return await _with_timeout(
                _search_knowledge_bases_best_effort(
                    request,
                    allowed_kb_ids,
                    conversation_history_for_rewrite=_conversation_history_for_query_rewrite(conversation_history),
                    failure_label="Knowledge base search",
                ),
                _GATHER_TIMEOUT_KB_SEARCH,
                None,
                "kb_search",
            )

        kb_search_awaitable = (
            _search_kb_with_authorized_history()
            if defer_kb_search_until_history
            else _with_timeout(
                _search_knowledge_bases_best_effort(
                    request,
                    allowed_kb_ids,
                    conversation_history_for_rewrite=None,
                    failure_label="Knowledge base search",
                ),
                _GATHER_TIMEOUT_KB_SEARCH,
                None,
                "kb_search",
            )
        )
        file_contents_task = asyncio.create_task(
            gather_authorized_attachment_contents(request.attachment_ids, current_user)
        )
        context_refs_task = asyncio.create_task(
            _with_timeout(
                _resolve_context_refs_best_effort(
                    request.context_refs,
                    failure_label="Context reference resolution",
                ),
                _GATHER_TIMEOUT_CONTEXT_REFS,
                [],
                "context_refs",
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
                label="chat archival_recall",
            )
        )
        conversation_recall_task = asyncio.create_task(
            recall_conversations_for_memory_policy(
                memory_policy=request.memory_policy,
                user_id=current_user.auth0_user_id,
                agent_id=agent_db_id,
                query=request.message,
                timeout_sec=_GATHER_TIMEOUT_CONVERSATION_RECALL,
                label="chat conversation_recall",
            )
        )
        user_profile_task = asyncio.create_task(
            _with_timeout(_fetch_user_profile(), _GATHER_TIMEOUT_USER_PROFILE, {}, "user_profile")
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
            _with_timeout(
                load_db_prompt_blocks(None, include_disabled=True),
                _GATHER_TIMEOUT_CONTEXT_BLOCKS,
                [],
                "prompt_block_rows",
            )
        )
        prompt_configs = await _load_prompt_configs_or_cancel(
            current_user.auth0_user_id,
            [*pre_llm_tasks, all_db_prompt_blocks_task],
        )
        prompt_config = _prompt_config_for_agent(prompt_configs, agent)
        all_db_prompt_blocks = await all_db_prompt_blocks_task
        prompt_blocks_task = asyncio.create_task(
            _build_prompt_block_sources_for_agent(
                agent,
                prompt_configs=prompt_configs,
                preload_only=False,
                label="prompt_blocks",
                db_prompt_blocks=all_db_prompt_blocks,
            )
        )
        sub_agent_prompt_blocks_task = asyncio.create_task(
            _with_timeout(
                _build_sub_agent_prompt_block_sources(
                    agent,
                    prompt_configs=prompt_configs,
                    db_prompt_blocks=all_db_prompt_blocks,
                ),
                _GATHER_TIMEOUT_CONTEXT_BLOCKS,
                [],
                "sub_agent_prompt_blocks",
            )
        )

        (
            conv_history_result,
            file_contents,
            all_entities,
            kb_results,
            prompt_block_sources,
            sub_agent_prompt_block_sources,
            archival_recall_results,
            conversation_recall_matches,
            user_profile,
        ) = await _gather_or_cancel(
            [
                history_task,
                file_contents_task,
                context_refs_task,
                kb_search_task,
                prompt_blocks_task,
                sub_agent_prompt_blocks_task,
                archival_recall_task,
                conversation_recall_task,
                user_profile_task,
            ]
        )

        (
            conversation_history,
            conversation_history_seq_map,
            preloaded_last_response,
            conversation_origin_type,
        ) = conv_history_result  # type: ignore[misc]
        is_system_chat_run = _is_system_chat_origin(conversation_origin_type)
        context_blocks_snapshot, db_prompt_blocks = prompt_block_sources  # type: ignore[misc]
        context_snapshot_map = build_context_snapshot_map(agent, id, context_blocks_snapshot)
        for sub_agent, sub_agent_id, sub_snapshot in sub_agent_prompt_block_sources:
            context_snapshot_map.update(build_context_snapshot_map(sub_agent, sub_agent_id, sub_snapshot))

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
                label="chat format_conversation_recall",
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

        # Final user content: enriched text for normal messages,
        # structured content-parts (text + image URLs) for vision.
        agent_input = build_user_content(
            enriched_text=llm_input,
            file_contents=file_contents,
            model=request.model,
            image_detail=request.image_detail,
            has_images=has_images,
        )

        kwargs = _build_runtime_kwargs(
            request,
            include_capability_overrides=True,
            include_llm_overrides=True,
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
        if request.memory_policy:
            request_context["memory_policy"] = request.memory_policy.model_dump()
        prompt_block_overrides = dynamic_prompt_block_overrides(all_db_prompt_blocks)
        if prompt_block_overrides:
            request_context["_prompt_block_overrides"] = prompt_block_overrides

        prompt_block_payloads = list(db_prompt_blocks or [])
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
        request_context["_context_snapshots"] = context_snapshot_map

        initial_seq = await _reserve_seq_and_persist_user_message(
            conversation_id=conversation_id,
            message_id=message_id,
            content=request.message,
            log_label="agent",
            enrichment_data=enrichment_data,
            turn_input=persisted_turn_input,
            attachment_ids=request.attachment_ids,
        )
        _persisted_conversation_id = conversation_id

        runtime_call_id = _runtime_call_id(request, "agent")
        await _ensure_runtime_call_id_available(runtime_call_id)
        _conversation_run_id, _in_progress_marker_id = await _start_conversation_run_best_effort(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=runtime_call_id,
            user_id=current_user.auth0_user_id,
            agent_id=agent_db_id,
            stream=request.stream,
            origin_type=origin_type,
            client_call_id=request.call_id,
        )
        event_generator = agent.run(
            input=agent_input,
            stream=request.stream,
            verbose=request.verbose,
            call_id=runtime_call_id,
            conversation_id=conversation_id,
            # Pass the persisted user message part ID so downstream tools can
            # attribute artifact writes/updates to the originating request.
            message_id=message_id,
            conversation_history=conversation_history,
            conversation_history_seq_map=conversation_history_seq_map,
            capability_query=request.message,
            request_context=request_context,
            initial_seq=initial_seq,
            history_preloaded=True,
            # Skip ResponseChainManager's DB lookup — already loaded the
            # conversation row above for checkpoint windowing.
            preloaded_last_response=preloaded_last_response,
            last_response_prechecked=True,
            allow_background_cold_start_summary=False,
            **kwargs,
        )

        # Return response
        if request.stream:
            try:
                if not is_system_chat_run and _conversation_needs_auto_title(conversation):
                    fire_and_forget(
                        _generate_title_background(conversation_id, request.message),
                        description="generate conversation title",
                    )
                # Consume the agent run in a detached task. The browser's SSE
                # connection is now only a live subscriber; navigating away
                # closes the stream without cancelling the underlying run.
                # Register the idle watchdog before the relay so the relay's
                # attach (on first stream() consumption) finds it and the
                # never-attached fast path can never arm it.
                await _register_detached_run_watchdog(runtime_call_id)
                relay = _DetachedSseRelay(root_call_id=runtime_call_id, conversation_id=conversation_id)

                async def _consume_detached_stream():
                    nonlocal _conversation_run_finalized

                    await _consume_detached_chat_stream(
                        event_generator=event_generator,
                        relay=relay,
                        conversation_id=conversation_id,
                        user_id=current_user.auth0_user_id,
                        tenant_name=current_user.tenant_name,
                        agent_id=agent._db_agent_id,
                        root_call_id=runtime_call_id,
                        request_lock_acquired=_request_lock_acquired,
                        request_lock_key=_request_lock_key,
                        request_lock_owner_token=_request_lock_owner_token,
                        conversation_run_id=_conversation_run_id,
                        in_progress_marker_id=_in_progress_marker_id,
                        schedule_memory=not is_system_chat_run,
                    )
                    _conversation_run_finalized = True

                response = create_sse_response(relay.stream(), cancel_on_disconnect=False)
                fire_and_forget(
                    _consume_detached_stream(),
                    description=f"detached chat execution {conversation_id}",
                )
                _execution_handed_off = True
                return response
            except asyncio.CancelledError:
                if _sse_slot_acquired:
                    release_sse_slot()
                    _sse_slot_acquired = False
                raise
            except Exception:
                if _sse_slot_acquired:
                    release_sse_slot()
                    _sse_slot_acquired = False
                raise
        else:
            events = await collect_events_to_json(event_generator)
            for event in events:
                await _record_conversation_run_event_markers(
                    event=event,
                    conversation_id=conversation_id,
                    user_id=current_user.auth0_user_id,
                    run_id=_conversation_run_id,
                )
            final_status, error_info = _derive_run_status_from_events(events, root_call_id=runtime_call_id)
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=conversation_id,
                user_id=current_user.auth0_user_id,
                status=final_status,
                error_info=error_info,
            )
            _conversation_run_finalized = True
            _execution_handed_off = True
            if not is_system_chat_run and _conversation_needs_auto_title(conversation):
                fire_and_forget(
                    _generate_title_background(conversation_id, request.message),
                    description="generate conversation title",
                )
            # Mirror the detached streaming path: only schedule sleep-time
            # memory processing on a successful run. Failed/errored runs
            # leave the memory tier untouched so a partial or broken turn
            # doesn't seed misleading recollections.
            if final_status == "completed" and not is_system_chat_run:
                schedule_memory_creation(
                    conversation_id,
                    current_user.auth0_user_id,
                    current_user.tenant_name,
                    agent_id=agent._db_agent_id,
                )
            # Non-stream path: LLM work is done; release the dedup lock now
            # so fast-follow retries aren't blocked by a TTL with nothing to protect.
            if _request_lock_acquired and _request_lock_key is not None:
                await release_request_lock(
                    current_user.tenant_name,
                    _request_lock_key[0],
                    _request_lock_key[1],
                    owner_token=_request_lock_owner_token,
                )
                _request_lock_acquired = False
            return await _chat_response_payload(
                events=events,
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=runtime_call_id,
            )

    except asyncio.CancelledError:
        if _request_lock_acquired and _request_lock_key is not None and not _execution_handed_off:
            await release_request_lock(
                current_user.tenant_name,
                _request_lock_key[0],
                _request_lock_key[1],
                owner_token=_request_lock_owner_token,
            )
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        raise
    except HTTPException as http_exc:
        # Release critical capacity guards before best-effort persistence:
        # cancellation during the persistence awaits must not strand the lock
        # or SSE slot until TTL.
        if _request_lock_acquired and _request_lock_key is not None and not _execution_handed_off:
            await release_request_lock(
                current_user.tenant_name,
                _request_lock_key[0],
                _request_lock_key[1],
                owner_token=_request_lock_owner_token,
            )
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_persisted_conversation_id or (_request_lock_key[0] if _request_lock_key else ""),
                user_id=current_user.auth0_user_id,
                status="failed",
                error_info={
                    "error_type": redact_text(type(http_exc).__name__, max_chars=256),
                    "error_message": redact_text(str(http_exc.detail or http_exc)),
                },
            )
            _conversation_run_finalized = True
        if _persisted_conversation_id:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=http_exc.detail or str(http_exc),
            )
        raise
    except HistoryBudgetExceeded as exc:
        # Surface as 413 Payload Too Large rather than a generic 500 so callers
        # can distinguish "the model can't fit one message" from a server bug.
        detail = (
            f"Context too large to recover: most recent message is "
            f"{exc.message_tokens} tokens, exceeds the model's per-message "
            f"budget of {exc.budget_tokens}."
        )
        if _request_lock_acquired and _request_lock_key is not None and not _execution_handed_off:
            await release_request_lock(
                current_user.tenant_name,
                _request_lock_key[0],
                _request_lock_key[1],
                owner_token=_request_lock_owner_token,
            )
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_persisted_conversation_id or (_request_lock_key[0] if _request_lock_key else ""),
                user_id=current_user.auth0_user_id,
                status="failed",
                error_info={"error_type": "HistoryBudgetExceeded", "error_message": detail},
            )
            _conversation_run_finalized = True
        if _persisted_conversation_id and not _execution_handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type="HistoryBudgetExceeded",
                error_message=detail,
            )
        raise HTTPException(status_code=413, detail=detail) from exc
    except Exception as e:
        logger.exception("Error chatting with agent")
        if _request_lock_acquired and _request_lock_key is not None and not _execution_handed_off:
            await release_request_lock(
                current_user.tenant_name,
                _request_lock_key[0],
                _request_lock_key[1],
                owner_token=_request_lock_owner_token,
            )
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_persisted_conversation_id or (_request_lock_key[0] if _request_lock_key else ""),
                user_id=current_user.auth0_user_id,
                status="failed",
                error_info={
                    "error_type": redact_text(type(e).__name__, max_chars=256),
                    "error_message": redact_text(str(e)),
                },
            )
            _conversation_run_finalized = True
        if _persisted_conversation_id and not _execution_handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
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
    return await chat_with_agent(
        request=request,
        id=id,
        current_user=current_principal,
        credentials=credentials,
    )


async def _load_sub_agent_child_ids() -> set[str]:
    """Return agent IDs that are children in agent_subagents."""
    db = await get_database()
    try:
        async with db.async_session_factory() as session:
            rows = await session.execute(text("SELECT DISTINCT child_id::text FROM agent_subagents"))
            return {str(row[0]) for row in rows if row and row[0]}
    except (RuntimeError, ValueError, OSError) as exc:
        logger.warning(f"Failed to load sub-agent IDs for eval listing: {exc}")
        return set()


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
        display_name = await resolve_agent_display_name(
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
    # Defense-in-depth: if anything between ``try_acquire_sse_slot`` and the
    # successful hand-off to the SSE response raises, we must release the SSE
    # slot in the outer except clauses. The SSE layer itself releases on stream
    # end / client disconnect, but it can only do that once the generator has
    # been wrapped in a ``StreamingResponse`` and returned to the client.
    _sse_slot_acquired = False
    _sse_slot_handed_off = False
    _conversation_run_id: str | None = None
    _in_progress_marker_id: str | None = None
    _conversation_run_finalized = False
    _direct_tool_conversation_id: str | None = None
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
        agent_scope_id = _resolve_agent_db_id(agent, id)
        # Unconditional so a sub-agent owner without ``_db_agent_id``
        # clears the parent's value set above instead of letting it
        # leak into the tool's execution context. Same applies to the
        # name — without the paired clear, a tool routed to a sub-agent
        # would still attribute LLM calls to the parent.
        set_agent_id(tool_owner._db_agent_id)
        set_agent_name(tool_owner.name)
        tool_owner_db_id = _resolve_agent_db_id(tool_owner, id)

        idempotency_key = request.idempotency_key or (
            idempotency_key_header.strip() if idempotency_key_header else None
        )
        message_id = request.message_id or idempotency_key or f"msg_{uuid.uuid4().hex}"

        # Idempotency lock first — only client-supplied ``idempotency_key``
        # requests get dedup, and they short-circuit before any DB work to
        # avoid creating a conversation row for a duplicate retry. The lock
        # keys on (agent, tool, idempotency_key) since the actual conversation
        # id is server-generated and not known yet. One-shot direct tool calls
        # (random ``message_id``) skip the lock — there's nothing meaningful
        # to dedup against.
        lock_id = idempotency_key
        lock_acquired = False
        lock_owner_token: str | None = None
        lock_conversation_key = f"direct_tool:{id}:{tool_id}"
        if lock_id:
            lock_acquired = await try_acquire_request_lock(
                tenant_id=current_user.tenant_name,
                conversation_id=lock_conversation_key,
                message_id=lock_id,
                ttl_sec=DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30,
            )
            if not lock_acquired:
                raise HTTPException(
                    status_code=409,
                    detail="Duplicate direct tool request: idempotency_key is already processing.",
                )
            lock_owner_token = get_request_lock_owner_token(
                tenant_id=current_user.tenant_name,
                conversation_id=lock_conversation_key,
                message_id=lock_id,
            )

        # Wrap *everything* between the lock acquisition and the existing
        # streaming/non-streaming try-finally blocks in this outer
        # try/finally so an exception in `run_kwargs` construction or
        # `tool.run()` releases the lock instead of leaking it for `ttl_sec`.
        # The streaming path takes ownership via `release_handled_by_stream`
        # so the generator's own finally (which releases on stream end or
        # client disconnect) doesn't double-release.
        release_handled_by_stream = False
        try:
            if request.stream:
                if not await try_acquire_sse_slot(
                    tenant_id=current_user.tenant_name,
                    user_id=current_user.auth0_user_id,
                ):
                    raise HTTPException(status_code=503, detail="Server at streaming capacity")
                _sse_slot_acquired = True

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
            _direct_tool_conversation_id = conversation_id
            runtime_call_id = build_call_id("tool")
            await _ensure_runtime_call_id_available(runtime_call_id)

            _conversation_run_id, _in_progress_marker_id = await _start_conversation_run_best_effort(
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=runtime_call_id,
                user_id=current_user.auth0_user_id,
                agent_id=tool_owner_db_id,
                stream=request.stream,
                origin_type=origin_type,
            )

            tool_seq = await ConversationService.reserve_seq_block(conversation_id, block_size=1)
            execution_part_started = False
            await ExecutionService.start_execution_part(
                call_id=runtime_call_id,
                conversation_id=conversation_id,
                tool_name=tool.name,
                part_type="tool_request",
                input_data=request.arguments,
                parent_call_id=None,
                root_call_id=runtime_call_id,
                display_metadata=tool.get_display_metadata() if hasattr(tool, "get_display_metadata") else None,
                seq=tool_seq,
                status="running",
            )
            execution_part_started = True

            run_kwargs: dict[str, Any] = {
                "input": request.arguments,
                "call_id": runtime_call_id,
                "root_call_id": runtime_call_id,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "stream": request.stream,
            }
            if tool_owner.tool_manager.has_approval_override(tool.name):
                run_kwargs["approval_config_override"] = tool_owner.tool_manager.get_approval_override(tool.name)

            event_generator = _direct_tool_persisting_stream(
                event_generator=tool.run(**run_kwargs),
                conversation_id=conversation_id,
                call_id=runtime_call_id,
                execution_part_started=execution_part_started,
            )

            if request.stream:
                # Register the idle watchdog before the relay so the relay's
                # attach finds it and the never-attached fast path can never
                # arm it (see _DetachedRunIdleWatchdog).
                await _register_detached_run_watchdog(runtime_call_id)
                relay = _DetachedSseRelay(root_call_id=runtime_call_id, conversation_id=conversation_id)

                async def _consume_detached_stream():
                    nonlocal _conversation_run_finalized

                    await _consume_detached_chat_stream(
                        event_generator=event_generator,
                        relay=relay,
                        conversation_id=conversation_id,
                        user_id=current_user.auth0_user_id,
                        tenant_name=current_user.tenant_name,
                        agent_id=getattr(tool_owner, "_db_agent_id", None),
                        root_call_id=runtime_call_id,
                        request_lock_acquired=lock_acquired,
                        request_lock_key=(lock_conversation_key, lock_id) if lock_acquired and lock_id else None,
                        request_lock_owner_token=lock_owner_token,
                        conversation_run_id=_conversation_run_id,
                        in_progress_marker_id=_in_progress_marker_id,
                        schedule_memory=False,
                    )
                    _conversation_run_finalized = True

                response = create_sse_response(relay.stream(), cancel_on_disconnect=False)
                fire_and_forget(
                    _consume_detached_stream(),
                    description=f"detached direct tool execution {conversation_id}",
                )
                # Slot ownership now belongs to the SSE response; the
                # detached background consumer owns the idempotency lock.
                _sse_slot_handed_off = True
                release_handled_by_stream = True
                return response

            events = await collect_events_to_json(event_generator)
            for event in events:
                await _record_conversation_run_event_markers(
                    event=event,
                    conversation_id=conversation_id,
                    user_id=current_user.auth0_user_id,
                    run_id=_conversation_run_id,
                )
            final_status, error_info = _derive_run_status_from_events(events, root_call_id=runtime_call_id)
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=conversation_id,
                user_id=current_user.auth0_user_id,
                status=final_status,
                error_info=error_info,
            )
            _conversation_run_finalized = True
            return {"events": events, "conversation_id": conversation_id, "message_id": message_id}
        finally:
            if not release_handled_by_stream and lock_acquired and lock_id:
                await release_request_lock(
                    current_user.tenant_name,
                    lock_conversation_key,
                    lock_id,
                    owner_token=lock_owner_token,
                )

    except asyncio.CancelledError:
        if _sse_slot_acquired and not _sse_slot_handed_off:
            release_sse_slot()
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_direct_tool_conversation_id or "",
                user_id=current_user.auth0_user_id,
                status="cancelled",
                error_info={"error_type": "CancelledError", "error_message": "Direct tool request was cancelled."},
            )
        raise
    except HTTPException:
        if _sse_slot_acquired and not _sse_slot_handed_off:
            release_sse_slot()
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_direct_tool_conversation_id or "",
                user_id=current_user.auth0_user_id,
                status="failed",
                error_info={"error_type": "HTTPException", "error_message": "Direct tool request failed."},
            )
        raise
    except Exception as e:
        if _sse_slot_acquired and not _sse_slot_handed_off:
            release_sse_slot()
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_direct_tool_conversation_id or "",
                user_id=current_user.auth0_user_id,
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
    _execution_handed_off = False
    _request_lock_acquired = False
    _request_lock_key: tuple[str, str] | None = None
    _request_lock_owner_token: str | None = None
    _conversation_run_id: str | None = None
    _in_progress_marker_id: str | None = None
    _conversation_run_finalized = False
    _sse_slot_acquired = False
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

        requested_conversation_id, message_id = extract_client_continuation_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30
        if requested_conversation_id is not None:
            _request_lock_acquired = await try_acquire_request_lock(
                tenant_id=current_user.tenant_name,
                conversation_id=requested_conversation_id,
                message_id=message_id,
                ttl_sec=request_lock_ttl_sec,
            )
            if not _request_lock_acquired:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Duplicate request: a previous direct sub-agent submission with this "
                        "conversation_id and message_id is still processing. Wait for it to complete "
                        "or fetch the conversation state via GET /api/v1/conversations/{conversation_id}/stream."
                    ),
                )
            _request_lock_key = (requested_conversation_id, message_id)
            _request_lock_owner_token = get_request_lock_owner_token(
                tenant_id=current_user.tenant_name,
                conversation_id=requested_conversation_id,
                message_id=message_id,
            )

        if request.stream:
            if not await try_acquire_sse_slot(
                tenant_id=current_user.tenant_name,
                user_id=current_user.auth0_user_id,
            ):
                raise HTTPException(status_code=503, detail="Server at streaming capacity")
            _sse_slot_acquired = True

        # New-thread requests skip the request lock because there is no stable
        # client conversation id to key on before the server-generated row
        # exists. Origin-based dedup catches same-origin retries during
        # resolution below, matching the chat endpoint.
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
        _require_conversation_agent_scope(
            conversation,
            sub_agent_db_id,
            surface="Direct sub-agent",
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

        async def _rebuild_history():
            """Load prior direct-sub-agent history before the current message is persisted."""
            if is_new_conversation:
                return [], None
            from framework.agents.agent import Agent

            try:
                return await Agent._rebuild_llm_history_from_parts(
                    conversation_id,
                    parent_call_id=None,
                    include_seq_map=True,
                    user_timezone=request.client_timezone,
                )
            except ValueError as e:
                logger.warning(
                    f"Skipping direct sub-agent history for conversation {conversation_id!r} "
                    f"due to integrity validation: {e}"
                )
            return [], None

        defer_kb_search_until_history = bool(allowed_kb_ids and _effective_enable_query_rewrite(request))
        history_task = asyncio.create_task(_rebuild_history())

        async def _search_kb_with_authorized_history():
            conversation_history, _ = await asyncio.shield(history_task)
            return await _with_timeout(
                _search_knowledge_bases_best_effort(
                    request,
                    allowed_kb_ids,
                    conversation_history_for_rewrite=_conversation_history_for_query_rewrite(conversation_history),
                    failure_label="Direct sub-agent knowledge base search",
                ),
                _GATHER_TIMEOUT_KB_SEARCH,
                None,
                "direct_sub_agent kb_search",
            )

        kb_search_awaitable = (
            _search_kb_with_authorized_history()
            if defer_kb_search_until_history
            else _with_timeout(
                _search_knowledge_bases_best_effort(
                    request,
                    allowed_kb_ids,
                    conversation_history_for_rewrite=None,
                    failure_label="Direct sub-agent knowledge base search",
                ),
                _GATHER_TIMEOUT_KB_SEARCH,
                None,
                "direct_sub_agent kb_search",
            )
        )
        file_contents_task = asyncio.create_task(
            gather_authorized_attachment_contents(request.attachment_ids, current_user)
        )
        context_refs_task = asyncio.create_task(
            _with_timeout(
                _resolve_context_refs_best_effort(
                    request.context_refs,
                    failure_label="Direct sub-agent context reference resolution",
                ),
                _GATHER_TIMEOUT_CONTEXT_REFS,
                [],
                "direct_sub_agent context_refs",
            )
        )
        kb_search_task = asyncio.create_task(kb_search_awaitable)
        archival_recall_task = asyncio.create_task(
            recall_archival_for_memory_policy(
                memory_policy=request.memory_policy,
                user_id=current_user.auth0_user_id,
                message=request.message,
                agent_id=sub_agent_db_id,
                timeout_sec=_GATHER_TIMEOUT_ARCHIVAL_RECALL,
                label="direct_sub_agent archival_recall",
            )
        )
        conversation_recall_task = asyncio.create_task(
            recall_conversations_for_memory_policy(
                memory_policy=request.memory_policy,
                user_id=current_user.auth0_user_id,
                agent_id=sub_agent_db_id,
                query=request.message,
                timeout_sec=_GATHER_TIMEOUT_CONVERSATION_RECALL,
                label="direct_sub_agent conversation_recall",
            )
        )
        user_profile_task = asyncio.create_task(
            _with_timeout(_fetch_user_profile(), _GATHER_TIMEOUT_USER_PROFILE, {}, "direct_sub_agent user_profile")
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
            _with_timeout(
                load_db_prompt_blocks(None, include_disabled=True),
                _GATHER_TIMEOUT_CONTEXT_BLOCKS,
                [],
                "direct_sub_agent prompt_block_rows",
            )
        )
        prompt_configs = await _load_prompt_configs_or_cancel(
            current_user.auth0_user_id,
            [*pre_llm_tasks, all_db_prompt_blocks_task],
        )
        prompt_config = _prompt_config_for_agent(prompt_configs, sub_agent)
        all_db_prompt_blocks = await all_db_prompt_blocks_task
        prompt_blocks_task = asyncio.create_task(
            _build_prompt_block_sources_for_agent(
                sub_agent,
                prompt_configs=prompt_configs,
                preload_only=False,
                label="direct_sub_agent prompt_blocks",
                db_prompt_blocks=all_db_prompt_blocks,
            )
        )

        (
            conv_history_result,
            file_contents,
            all_entities,
            kb_results,
            archival_recall_results,
            conversation_recall_matches,
            user_profile,
            prompt_block_sources,
        ) = await _gather_or_cancel([*pre_llm_tasks, prompt_blocks_task])
        conversation_history, conversation_history_seq_map = conv_history_result  # type: ignore[misc]
        _context_blocks_snapshot, db_prompt_blocks = prompt_block_sources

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
                label="direct_sub_agent format_conversation_recall",
            )
        else:
            conversation_recall_body = None

        request_context = _build_request_context(
            current_user=current_user,
            agent_name=sub_agent.name,
            user_settings=user_settings,
            client_timezone=request.client_timezone,
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=request.session_context,
        )
        if request.memory_policy:
            request_context["memory_policy"] = request.memory_policy.model_dump()

        memory_reminder_blocks: list[str] = []
        enrichment_data = _inject_memory_reminders(
            archival_recall_results,
            conversation_recall_body,
            memory_reminder_blocks,
            enrichment_data,
        )

        sub_agent_input = build_user_content(
            enriched_text=llm_input,
            file_contents=file_contents,
            model=request.model,
            image_detail=request.image_detail,
            has_images=has_images,
        )
        kwargs = _build_runtime_kwargs(
            request,
            # Pass through capability overrides so the
            # sub-agent body's overrides reach the runtime (mirrors chat).
            include_capability_overrides=True,
            include_llm_overrides=True,
        )

        prompt_block_overrides = dynamic_prompt_block_overrides(db_prompt_blocks)
        if prompt_block_overrides:
            request_context["_prompt_block_overrides"] = prompt_block_overrides
        request_context["_context_snapshots"] = build_context_snapshot_map(
            sub_agent,
            subagent_id,
            _context_blocks_snapshot,
        )
        prompt_block_payloads = list(db_prompt_blocks or [])
        if request.prompt_blocks:
            prompt_block_payloads.extend(
                await prompt_block_payloads_for_principal(request.prompt_blocks, current_principal=current_user)
            )
        runtime_prompt_groups = route_prompt_blocks(prompt_block_payloads)
        registered_prompt_groups = route_configured_registered_prompt_blocks(
            _context_blocks_snapshot,
            agent_name=sub_agent.name,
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
            sub_agent_input,
            request_context=request_context,
            runtime_prompt_groups=runtime_prompt_groups,
            registered_prompt_groups=registered_prompt_groups,
            reminder_blocks=memory_reminder_blocks,
        )

        initial_seq = await _reserve_seq_and_persist_user_message(
            conversation_id=conversation_id,
            message_id=message_id,
            content=request.message,
            log_label="direct sub-agent",
            enrichment_data=enrichment_data,
            turn_input=persisted_turn_input,
            attachment_ids=request.attachment_ids,
        )
        _persisted_conversation_id = conversation_id

        runtime_call_id = _runtime_call_id(request, "subagent")
        await _ensure_runtime_call_id_available(runtime_call_id)
        _conversation_run_id, _in_progress_marker_id = await _start_conversation_run_best_effort(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=runtime_call_id,
            user_id=current_user.auth0_user_id,
            agent_id=sub_agent_db_id,
            stream=request.stream,
            origin_type=origin_type,
            client_call_id=request.call_id,
        )
        event_generator = sub_agent.execute_as_tool(
            message=sub_agent_input,
            stream=request.stream,
            verbose=request.verbose,
            call_id=runtime_call_id,
            root_call_id=runtime_call_id,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            conversation_history_seq_map=conversation_history_seq_map,
            history_preloaded=True,
            initial_seq=initial_seq,
            request_context=request_context,
            **kwargs,
        )

        if request.stream:
            try:
                # Register the idle watchdog before the relay so the relay's
                # attach finds it and the never-attached fast path can never
                # arm it (see _DetachedRunIdleWatchdog).
                await _register_detached_run_watchdog(runtime_call_id)
                relay = _DetachedSseRelay(root_call_id=runtime_call_id, conversation_id=conversation_id)

                async def _consume_detached_stream():
                    nonlocal _conversation_run_finalized

                    await _consume_detached_chat_stream(
                        event_generator=event_generator,
                        relay=relay,
                        conversation_id=conversation_id,
                        user_id=current_user.auth0_user_id,
                        tenant_name=current_user.tenant_name,
                        agent_id=getattr(sub_agent, "_db_agent_id", None),
                        root_call_id=runtime_call_id,
                        request_lock_acquired=_request_lock_acquired,
                        request_lock_key=_request_lock_key,
                        request_lock_owner_token=_request_lock_owner_token,
                        conversation_run_id=_conversation_run_id,
                        in_progress_marker_id=_in_progress_marker_id,
                    )
                    _conversation_run_finalized = True

                response = create_sse_response(relay.stream(), cancel_on_disconnect=False)
                fire_and_forget(
                    _consume_detached_stream(),
                    description=f"detached direct sub-agent execution {conversation_id}",
                )
                _execution_handed_off = True
                return response
            except asyncio.CancelledError:
                if _sse_slot_acquired:
                    release_sse_slot()
                    _sse_slot_acquired = False
                raise
            except Exception:
                if _sse_slot_acquired:
                    release_sse_slot()
                    _sse_slot_acquired = False
                raise
        else:
            events = await collect_events_to_json(event_generator)
            for event in events:
                await _record_conversation_run_event_markers(
                    event=event,
                    conversation_id=conversation_id,
                    user_id=current_user.auth0_user_id,
                    run_id=_conversation_run_id,
                )
            final_status, error_info = _derive_run_status_from_events(events, root_call_id=runtime_call_id)
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=conversation_id,
                user_id=current_user.auth0_user_id,
                status=final_status,
                error_info=error_info,
            )
            _conversation_run_finalized = True
            if _request_lock_acquired and _request_lock_key is not None:
                await release_request_lock(
                    current_user.tenant_name,
                    _request_lock_key[0],
                    _request_lock_key[1],
                    owner_token=_request_lock_owner_token,
                )
                _request_lock_acquired = False
            _execution_handed_off = True
            return {"events": events, "conversation_id": conversation_id, "message_id": message_id}
    except asyncio.CancelledError:
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_persisted_conversation_id or "",
                user_id=current_user.auth0_user_id,
                status="cancelled",
                error_info={
                    "error_type": "CancelledError",
                    "error_message": "Direct sub-agent request was cancelled.",
                },
            )
            _conversation_run_finalized = True
        raise
    except HTTPException as http_exc:
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_persisted_conversation_id or "",
                user_id=current_user.auth0_user_id,
                status="failed",
                error_info={
                    "error_type": redact_text(type(http_exc).__name__, max_chars=256),
                    "error_message": redact_text(str(http_exc.detail)),
                },
            )
            _conversation_run_finalized = True
        if _persisted_conversation_id:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=http_exc.detail or str(http_exc),
            )
        raise
    except Exception as e:
        if _sse_slot_acquired and not _execution_handed_off:
            release_sse_slot()
            _sse_slot_acquired = False
        logger.exception("Error running sub-agent")
        if _conversation_run_id and not _conversation_run_finalized:
            await _finish_conversation_run_best_effort(
                run_id=_conversation_run_id,
                in_progress_marker_id=_in_progress_marker_id,
                conversation_id=_persisted_conversation_id or "",
                user_id=current_user.auth0_user_id,
                status="failed",
                error_info={
                    "error_type": redact_text(type(e).__name__, max_chars=256),
                    "error_message": redact_text(str(e)),
                },
            )
            _conversation_run_finalized = True
        if _persisted_conversation_id and not _execution_handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
            )
        raise HTTPException(status_code=500, detail="Internal error") from e
    finally:
        if not _execution_handed_off and _request_lock_acquired and _request_lock_key is not None:
            with contextlib.suppress(Exception):
                await release_request_lock(
                    current_user.tenant_name,
                    _request_lock_key[0],
                    _request_lock_key[1],
                    owner_token=_request_lock_owner_token,
                )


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

    async def compress_stream():
        call_id = f"compress_{conversation_id}"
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
            for md in message_dicts:
                if hasattr(md.get("role"), "value"):
                    md["role"] = md["role"].value  # type: ignore[index]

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
    sse_slot_acquired = False
    try:
        await prepare_manual_compression_job(
            job_id=background_job_id,
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
            conversation_id=conversation_id,
            agent_id=id,
        )
        manual_compression_job_prepared = True
        if not await try_acquire_sse_slot(
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
        ):
            raise HTTPException(status_code=503, detail="Server at streaming capacity")
        sse_slot_acquired = True
        return create_sse_response(compress_stream(), cancel_on_disconnect=False)
    except asyncio.CancelledError as exc:
        if manual_compression_job_prepared:
            await fail_manual_compression_job_best_effort(background_job_id, exc)
        if sse_slot_acquired:
            release_sse_slot()
        raise
    except Exception as exc:
        if manual_compression_job_prepared:
            await fail_manual_compression_job_best_effort(background_job_id, exc)
        if sse_slot_acquired:
            release_sse_slot()
        raise
