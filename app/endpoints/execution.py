# pyright: reportArgumentType=false
"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
from datetime import datetime, timezone
import json
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import text

from app.endpoints.principal_guards import require_machine_principal
from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from app.endpoints.shared import (
    BaseAgentRequest,
    SubAgentCallRequest,
    ToolCallRequest,
    collect_events_to_json,
    get_agent_by_id,
    get_agent_registry,
    logger,
)
from app.execution.attachments import (
    build_user_content,
    gather_attachment_contents,
)
from app.execution.request_preparation import (
    _build_request_context,
    _extract_personalization,
    _fetch_user_profile,
    _load_prompt_configs,
    _load_user_settings,
)

# Third-party / framework imports
from config.settings import (
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
    MAIN_AGENT_NAME,
)
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryConfig,
)
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import (
    set_agent_id,
    set_artifacts,
    set_knowledge_bases,
    set_personalization,
    set_skills,
)
from framework.database.connection import get_database
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.llm.model_registry import is_supported_model
from framework.memory.memory_service import recall_archival
from framework.memory.sleep_time import schedule_memory_creation
from framework.middleware.auth0_middleware import Auth0User, get_current_principal, get_current_user
from framework.models.enums import FileType
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.context_aggregation import build_llm_input_with_context_tags, build_turn_input_artifact
from framework.services.access_control_service import require_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.conversation_title_service import ConversationTitleService
from framework.services.execution_service import ExecutionService
from framework.streaming.artifact_parsers import refresh_tenant_artifact_types
from framework.utils.async_tasks import fire_and_forget

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_call_id,
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_ids,
)
from framework.utils.request_dedup import release_request_lock, try_acquire_request_lock
from framework.utils.sse import (
    DEFAULT_SSE_CONNECTION_TIMEOUT,
    create_sse_response,
    release_sse_slot,
    try_acquire_sse_slot,
)
from framework.vision import get_default_vision_model

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
)
internal_router = APIRouter(
    prefix="/internal/evals",
    tags=["agent-execution"],
)
security = HTTPBearer(auto_error=False)

# Initialize title service - will get LLM service from registry when needed
title_service = ConversationTitleService()

# Per-task timeouts for the parallel pre-LLM gather. Critical tasks
# (conversation history, attachments) have no timeout; enrichment tasks
# degrade gracefully on timeout so the request proceeds without them.
_GATHER_TIMEOUT_CONTEXT_REFS = 8.0
_GATHER_TIMEOUT_KB_SEARCH = 10.0
_GATHER_TIMEOUT_CONTEXT_BLOCKS = 8.0
_GATHER_TIMEOUT_ARCHIVAL_RECALL = 5.0
_GATHER_TIMEOUT_USER_PROFILE = 5.0
_GATHER_TIMEOUT_PROMPT_CONFIGS = 5.0


async def _with_timeout(coro, timeout_sec: float, default, label: str):
    """Run a coroutine with a timeout, returning *default* on expiry."""
    try:
        return await asyncio.wait_for(coro, timeout=timeout_sec)
    except asyncio.TimeoutError:
        logger.warning(f"Pre-LLM gather task '{label}' timed out after {timeout_sec:.1f}s — proceeding without it")
        return default


IMAGE_FILE_TYPES = FileType.image_types()


async def _init_authenticated_request(
    *,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str,
) -> tuple[dict[str, Any], Any]:
    """Common request init: set tool context, load user settings + agent in parallel.

    Returns (user_settings, agent).
    """
    _set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings, agent = await asyncio.gather(
        _load_user_settings(current_user.auth0_user_id),
        get_agent_by_id(agent_id),
    )
    return user_settings, agent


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
        try:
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
        except Exception:  # noqa: BLE001 — logged by _persist_user_message; agent proceeds
            logger.warning(
                f"User message persist failed (agent continues) conversation_id={conversation_id} "
                f"message_id={message_id} attachment_ids={attachment_ids}"
            )

    return initial_seq


def _build_runtime_kwargs(
    request: Any,
    *,
    additional_overrides: list[str],
    include_capability_overrides: bool = False,
    include_llm_overrides: bool = False,
) -> dict[str, Any]:
    """Build execution kwargs with normalized per-endpoint overrides."""
    kwargs = build_execution_kwargs(
        request,
        include_ids=False,
        include_capabilities=False,
        include_llm_overrides=include_llm_overrides,
        additional_overrides=additional_overrides,
    )
    kwargs.pop("stream", None)
    kwargs.pop("verbose", None)

    if include_capability_overrides:
        kwargs.update(build_capability_overrides(request))

    if include_llm_overrides:
        effort_override = getattr(request, "reasoning_effort_override", None)
        if effort_override is not None:
            kwargs["reasoning_effort_override"] = effort_override
        else:
            effort = getattr(request, "reasoning_effort", None)
            if effort is not None:
                kwargs["reasoning_effort"] = effort
        reasoning_summary = getattr(request, "reasoning_summary", None)
        if reasoning_summary is not None:
            kwargs["reasoning_summary"] = reasoning_summary

    return kwargs


async def _ensure_conversation_exists(
    *,
    conversation_id: str,
    current_user: Auth0User,
    agent_id: str,
    title: str = "New Conversation",
    agent_config: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> tuple[bool, Any]:
    """Ensure a conversation exists and is accessible.

    Returns:
        (is_new, conversation) — conversation is the existing record (or None if new).
    """
    existing = await ConversationService.get_conversation(conversation_id)
    if existing:
        await require_conversation_access(conversation_id, current_user.auth0_user_id)
        return False, existing

    conv, was_created = await ConversationService.ensure_conversation(
        user_id=current_user.auth0_user_id,
        conversation_id=conversation_id,
        title=title,
        agent_id=agent_id,
        agent_config=agent_config,
        metadata=metadata,
    )
    if not was_created:
        await require_conversation_access(conversation_id, current_user.auth0_user_id)
    return was_created, conv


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
            or raw.get("target_conversation_messages") != agent_cfg.target_conversation_messages
            or raw.get("preserve_recent_turns") != agent_cfg.preserve_recent_turns
        ):
            return None, None

        covered_until_seq = raw.get("covered_until_seq")
        if not isinstance(covered_until_seq, int) or covered_until_seq <= 0:
            return None, None

        return covered_until_seq, raw["summary_text"]
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Checkpoint window check failed: {e}")
        return None, None


# =============================================================================
# RESPONSE MODELS
# =============================================================================


class ConversationSummary(BaseModel):
    """Summary of a conversation for list responses."""

    conversation_id: str
    title: str | None
    agent_id: str | None
    created_at: str
    updated_at: str
    is_active: bool


class ConversationListResponse(BaseModel):
    """Response for listing conversations."""

    conversations: list[ConversationSummary]
    total: int
    limit: int
    offset: int


class MessageSummary(BaseModel):
    """Summary of a message in a conversation."""

    message_id: str
    conversation_id: str
    role: str
    content: str
    tool_calls: list[dict[str, Any]] | None
    timestamp: str


class FullConversationResponse(BaseModel):
    """Response for getting a full conversation with messages."""

    conversation: ConversationSummary
    messages: list[MessageSummary]


def _to_conversation_summary(conv: Any) -> ConversationSummary:
    return ConversationSummary(
        conversation_id=conv.conversation_id,
        title=conv.title or "New Conversation",
        agent_id=conv.agent_id,
        created_at=conv.created_at.isoformat(),
        updated_at=conv.updated_at.isoformat(),
        is_active=conv.is_active,
    )


async def _persist_error_assistant_message(
    conversation_id: str,
    error_type: str,
    error_message: str,
) -> None:
    """Persist an error assistant message so it survives page refresh."""
    try:
        error_seq = await ConversationService.reserve_seq_block(conversation_id, block_size=1)
        await ExecutionService.record_text_segment(
            conversation_id=conversation_id,
            call_id=f"err_{uuid.uuid4().hex[:12]}",
            parent_call_id=None,
            root_call_id=None,
            content="**Error**: Something went wrong while processing your request.",
            seq=error_seq,
            extra_metadata={
                "is_error": True,
                "error_type": error_type,
                "error_message": error_message,
            },
        )
    except Exception as e:  # noqa: BLE001 — must not mask original endpoint failure
        logger.error(f"Failed to persist error for conversation_id={conversation_id}: {e}")


async def _generate_title_background(conversation_id: str, user_message: str):
    """Background task to generate conversation title from first user message."""
    title = await title_service.generate_title(user_message, conversation_id, max_length=60)
    if not title:
        logger.warning(f"Title generation failed for {conversation_id}")


# =============================================================================
# CONTEXT PRE-WARM
# =============================================================================


@router.post("/context/warm")
async def warm_context(
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Pre-warm context blocks for the current user.

    Called by the frontend when the user opens the chat page so context data
    (CRM profile, tasks, knowledge bases) is cached before the first message.
    """
    _set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings = await _load_user_settings(current_user.auth0_user_id)

    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        set_personalization(personalization_data)

    # Bind agent_id so the available_<r>s blocks can resolve their junction
    # grants — without it they short-circuit to "" and the warm cache is empty.
    agent = await get_agent_by_id(MAIN_AGENT_NAME)
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)

    await prompt_block_registry.build_blocks(MAIN_AGENT_NAME, tier="session")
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
    """
    Execute an agent with the given message (tenant-scoped with user or machine auth).

    User tokens are propagated to downstream tools. Machine principals run with
    tenant/user context only, allowing internal proxy auth where supported.
    """
    # Streaming and non-streaming paths share most prep logic
    _persisted_conversation_id: str | None = None
    _execution_handed_off = False
    _request_lock_acquired = False
    _request_lock_key: tuple[str, str] | None = None
    try:
        # Dedup lock first: reject duplicates before expensive DB work.
        conversation_id, message_id = extract_client_ids(request)
        request_lock_ttl_sec = DEFAULT_SSE_CONNECTION_TIMEOUT if request.stream else 30
        _request_lock_acquired = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=conversation_id,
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
                    "GET /agent/conversations/{conversation_id}."
                ),
            )
        _request_lock_key = (conversation_id, message_id)

        user_settings, agent = await _init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=id,
        )

        # Apply user defaults from DB settings (only when request doesn't override).
        # Validate against the model registry so stale persisted values (from
        # removed/renamed models) don't produce opaque downstream LLM errors.
        if not request.model:
            selected_model = user_settings.get("model", {}).get("selectedModel")
            if selected_model and is_supported_model(selected_model):
                request.model = selected_model
        general_settings = user_settings.get("general", {})
        if request.reasoning_effort is None:
            settings_effort = general_settings.get("reasoningEffort")
            if settings_effort is not None:
                request.reasoning_effort = settings_effort
        if request.reasoning_summary is None:
            settings_summary = general_settings.get("reasoningSummary")
            if settings_summary is not None:
                request.reasoning_summary = settings_summary

        # Set personalization contextvar early so context blocks can read it
        # during the parallel gather below.
        personalization_data = _extract_personalization(user_settings)
        if personalization_data is not None:
            set_personalization(personalization_data)

        # Bind the agent-id contextvar so every available_<r>s prompt block
        # can resolve its junction-grant query during the pre-LLM gather below.
        # Without this the blocks short-circuit to "" and the LLM never sees
        # the agent's skill/artifact/KB catalog.
        if agent._db_agent_id:
            set_agent_id(agent._db_agent_id)

        # Per-call resource scope (allowlist) — narrows what the catalogs render.
        if request.skills:
            set_skills(request.skills)
        if request.artifacts:
            set_artifacts(request.artifacts)
        if request.knowledge_bases:
            set_knowledge_bases(request.knowledge_bases)

        # Prime the streaming middleware's per-tenant artifact-type cache so
        # tenant-created artifact XML tags get buffered and parsed. Defaults
        # stay available even if this fails.
        try:
            await refresh_tenant_artifact_types(current_user.tenant_name)
        except (RuntimeError, OSError) as e:
            logger.warning(f"Failed to prime artifact-type cache for tenant {current_user.tenant_name!r}: {e}")

        # --- Parallel pre-LLM setup ---
        # Conversation ensure, history rebuild, attachment processing, CRM
        # entities, KB search, and context block building are all
        # independent and run concurrently.

        agent_config = getattr(agent, "config_as_json", None)

        async def _ensure_and_rebuild_history():
            """Ensure conversation exists, then rebuild history if not new.

            Uses the memory checkpoint to window the parts query when possible:
            if a compatible checkpoint exists, only parts newer than its
            covered_until_seq are loaded and the checkpoint summary is prepended.

            Also extracts the persisted Responses API ``last_response_id`` from
            the loaded conversation's metadata so ``Agent._do()`` can seed it
            into ``ResponseChainManager`` without a second DB round-trip.
            """
            session_ctx = getattr(request, "session_context", None) or {}
            page_data = session_ctx.get("page") or {}
            conv_metadata: dict[str, Any] = {
                "auto_created": True,
                "first_message_at": datetime.now(timezone.utc).isoformat(),
                "source": session_ctx.get("source", "playground"),
            }
            if page_data.get("page_id"):
                conv_metadata["page_id"] = page_data["page_id"]

            is_new, conversation = await _ensure_conversation_exists(
                conversation_id=conversation_id,
                current_user=current_user,
                agent_id=id,
                agent_config=agent_config,
                metadata=conv_metadata,
            )

            preloaded_last_response: tuple[str, str] | None = None
            if conversation is not None:
                conv_meta = getattr(conversation, "metadata", None) or {}
                raw_state = conv_meta.get(ConversationService.LAST_RESPONSE_ID_METADATA_KEY)
                deserialized = ConversationService._deserialize_last_response_state(raw_state)
                if deserialized is not None:
                    preloaded_last_response = deserialized

            if not is_new:
                from framework.agents.agent import Agent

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
                    )
                    if summary_text and history is not None:
                        summary_msg = {
                            "role": "system",
                            "content": f"<conversation_summary>\n{summary_text}\n</conversation_summary>",
                        }
                        history.insert(0, summary_msg)
                        if seq_map is not None:
                            seq_map.insert(0, None)
                    return is_new, history, seq_map, preloaded_last_response
                except ValueError as e:
                    logger.warning(
                        "Skipping canonical history for conversation '%s' due to integrity validation: %s",
                        conversation_id,
                        e,
                    )
            return is_new, [], None, preloaded_last_response

        async def _resolve_context_refs():
            try:
                if not request.context_refs:
                    return []
                return await resolve_entities(request.context_refs)
            except Exception as e:  # noqa: BLE001 — non-fatal; entity resolution can fail for many reasons
                logger.warning(f"Context reference resolution failed (non-fatal): {e}")
                return []

        async def _search_kb():
            if not request.knowledge_bases:
                return None
            try:
                # Only load history + enable rewrite when the caller opted in.
                # Auto-enabling whenever history existed would add an LLM call
                # to every multi-turn KB search without explicit consent.
                history_for_rewrite = (
                    await ConversationService.recent_history_for_rewrite(conversation_id)
                    if request.enable_query_rewrite
                    else None
                )
                # Respect the caller's flag verbatim — the rewriter already
                # no-ops on empty history. Gating the flag on bool(history)
                # silently overrode the caller's intent when a conversation
                # existed but had no qualifying parts yet.
                search_result = await search_knowledge_bases_by_ids(
                    query=request.message,
                    kb_ids=request.knowledge_bases,
                    limit=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=request.enable_query_rewrite,
                    conversation_history=history_for_rewrite,
                )
                if search_result.get("results") and search_result["total_results"] > 0:
                    return search_result
            except Exception as e:  # noqa: BLE001 — non-fatal; vector DB can raise varied errors
                logger.warning(f"Knowledge base search failed (non-fatal): {e}")
            return None

        async def _fetch_attachments():
            try:
                return await gather_attachment_contents(request.attachment_ids)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def _recall_archival_memory():
            return await recall_archival(current_user.auth0_user_id, request.message or "") or None

        (
            conv_history_result,
            file_contents,
            all_entities,
            kb_results,
            context_blocks_snapshot,
            archival_recall_results,
            user_profile,
            prompt_configs,
        ) = await asyncio.gather(
            _ensure_and_rebuild_history(),
            _fetch_attachments(),
            _with_timeout(_resolve_context_refs(), _GATHER_TIMEOUT_CONTEXT_REFS, [], "context_refs"),
            _with_timeout(_search_kb(), _GATHER_TIMEOUT_KB_SEARCH, None, "kb_search"),
            _with_timeout(
                prompt_block_registry.build_blocks(agent.name, tier="session"),
                _GATHER_TIMEOUT_CONTEXT_BLOCKS,
                None,
                "context_blocks",
            ),
            _with_timeout(_recall_archival_memory(), _GATHER_TIMEOUT_ARCHIVAL_RECALL, None, "archival_recall"),
            _with_timeout(_fetch_user_profile(), _GATHER_TIMEOUT_USER_PROFILE, {}, "user_profile"),
            _with_timeout(
                _load_prompt_configs(current_user.auth0_user_id),
                _GATHER_TIMEOUT_PROMPT_CONFIGS,
                {},
                "prompt_configs",
            ),
        )  # type: ignore[assignment]  # pyright can't narrow asyncio.gather tuple elements

        (
            is_new_conversation,
            conversation_history,
            conversation_history_seq_map,
            preloaded_last_response,
        ) = conv_history_result  # type: ignore[misc]

        if request.attachment_ids and not file_contents:
            raise HTTPException(status_code=400, detail="No valid attachments found")

        # Auto-select vision model if images present
        has_images = any(fc.get("metadata", {}).get("file_type") in IMAGE_FILE_TYPES for fc in file_contents)  # type: ignore[union-attr]
        if has_images and not request.model:
            request.model = get_default_vision_model()

        # Build enriched text: raw message + KB/entity/file context + archival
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

        if archival_recall_results:
            recall_block = "<archival_memory>\n" + "\n".join(archival_recall_results) + "\n</archival_memory>"
            llm_input = recall_block + "\n\n" + llm_input
            if enrichment_data is None:
                enrichment_data = {}
            enrichment_data["archival_recall"] = {"count": len(archival_recall_results)}

        # Final user content: enriched text for normal messages,
        # structured content-parts (text + image URLs) for vision.
        agent_input = build_user_content(
            enriched_text=llm_input,
            file_contents=file_contents,
            model=request.model,
            image_detail=request.image_detail,
            has_images=has_images,
        )
        persisted_turn_input = build_turn_input_artifact(agent_input)

        kwargs = _build_runtime_kwargs(
            request,
            additional_overrides=["max_turns", "max_reflection_attempts", "selected_tools"],
            include_capability_overrides=True,
            include_llm_overrides=True,
        )
        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            client_timezone=getattr(request, "client_timezone", None),
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=getattr(request, "session_context", None),
        )
        # Store the snapshot so _prepare_request_context gets a cache hit.
        # None = timed out / failed (mixin skips rebuild); {} = no blocks configured.
        request_context["_context_snapshots"] = {agent.name: context_blocks_snapshot}

        # Reserve a unique seq range and persist the raw user message once.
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

        runtime_call_id = build_call_id("agent")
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
            request_context=request_context,
            initial_seq=initial_seq,  # Agent starts after user message seq
            history_preloaded=True,  # Skip redundant rebuild in _do()
            # Skip ResponseChainManager's DB lookup: we just loaded the
            # conversation row above for checkpoint windowing, so thread the
            # extracted last_response tuple through instead.
            preloaded_last_response=preloaded_last_response,
            last_response_prechecked=True,
            # Interactive chat stays correctness-first. If we want to revisit
            # deferred cold-start summarization, do it as an intentional
            # product change rather than a runtime toggle.
            allow_background_cold_start_summary=False,
            **kwargs,
        )

        # Return response
        if request.stream:
            if not await try_acquire_sse_slot():
                raise HTTPException(status_code=503, detail="Server at streaming capacity")
            try:
                if is_new_conversation:
                    fire_and_forget(
                        _generate_title_background(conversation_id, request.message),
                        description="generate conversation title",
                    )
                schedule_memory_creation(conversation_id, current_user.auth0_user_id, current_user.tenant_name)

                # Hold the request-dedup lock for the entire stream and
                # release as soon as the stream closes (success, failure, or
                # disconnect). This avoids duplicate execution when a stream
                # outlives the lock TTL.
                async def _stream_with_request_lock_release():
                    try:
                        async for event in event_generator:
                            yield event
                    finally:
                        if _request_lock_acquired and _request_lock_key is not None:
                            await release_request_lock(
                                current_user.tenant_name,
                                _request_lock_key[0],
                                _request_lock_key[1],
                            )

                response = create_sse_response(_stream_with_request_lock_release())
                _execution_handed_off = True
                return response
            except Exception:
                release_sse_slot()
                raise
        else:
            events = await collect_events_to_json(event_generator)
            _execution_handed_off = True
            if is_new_conversation:
                fire_and_forget(
                    _generate_title_background(conversation_id, request.message),
                    description="generate conversation title",
                )
            schedule_memory_creation(conversation_id, current_user.auth0_user_id, current_user.tenant_name)
            # Non-stream path: the LLM work is fully done by the time we
            # return, so release the dedup lock immediately so fast-follow
            # retries or idempotent client reruns aren't blocked by a TTL
            # that has nothing left to protect.
            if _request_lock_acquired and _request_lock_key is not None:
                await release_request_lock(
                    current_user.tenant_name,
                    _request_lock_key[0],
                    _request_lock_key[1],
                )
            return {"events": events}

    except HTTPException as http_exc:
        # Release the dedup lock on any post-acquisition failure so the
        # client can retry without waiting out the TTL.
        if _request_lock_acquired and _request_lock_key is not None and not _execution_handed_off:
            await release_request_lock(
                current_user.tenant_name,
                _request_lock_key[0],
                _request_lock_key[1],
            )
        if _persisted_conversation_id:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=http_exc.detail or str(http_exc),
            )
        raise
    except Exception as e:
        logger.exception("Error chatting with agent")
        if _request_lock_acquired and _request_lock_key is not None and not _execution_handed_off:
            await release_request_lock(
                current_user.tenant_name,
                _request_lock_key[0],
                _request_lock_key[1],
            )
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
    require_machine_principal(
        current_principal,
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
    if not db or not hasattr(db, "async_session_factory"):
        return set()

    try:
        async with db.async_session_factory() as session:
            rows = await session.execute(text("SELECT DISTINCT child_id::text FROM agent_subagents"))
            return {str(row[0]) for row in rows if row and row[0]}
    except (RuntimeError, ValueError, OSError) as exc:
        logger.warning("Failed to load sub-agent IDs for eval listing: %s", exc)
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
    require_machine_principal(
        current_principal,
        detail="Internal eval agents endpoint requires a machine principal.",
    )

    registry = get_agent_registry()
    agent_configs = await registry.list_active_agents(include_system_agents=True)
    if not include_subagents:
        child_ids = await _load_sub_agent_child_ids()
        if child_ids:
            agent_configs = [cfg for cfg in agent_configs if str(cfg.agent_id) not in child_ids]

    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )

    agents: list[dict[str, str | None]] = []
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, Exception) or agent is None:
            continue
        agents.append(
            {
                "id": cfg.agent_id,
                "name": agent.name,
                "label": getattr(agent, "label", None),
            }
        )

    return {"agents": agents}


# =============================================================================
# TOOL EXECUTION
# =============================================================================


@router.post("/{id}/tools/{tool_id}/run", name="run_tool")
async def run_tool_directly(
    request: ToolCallRequest,
    id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID or name"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Run a tool directly with the given arguments (tenant-scoped with bearer token)."""
    try:
        _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

        agent = await get_agent_by_id(id)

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

        # If tool not found on main agent and looking up by name, search sub-agents
        if not tool and not is_uuid:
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
                tool = sub_agent.tool_manager.get_tool(tool_id)
                if tool:
                    logger.info(f"Found tool '{tool_id}' on sub-agent '{sub_agent.name}'")
                    break

        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")

        conversation_id, message_id = extract_client_ids(request)

        event_generator = tool.run(
            input=json.dumps(request.arguments),
            conversation_id=conversation_id,
            message_id=message_id,
            stream=request.stream,
        )

        if request.stream:
            if not await try_acquire_sse_slot():
                raise HTTPException(status_code=503, detail="Server at streaming capacity")
            try:
                return create_sse_response(event_generator)
            except Exception:
                release_sse_slot()
                raise

        events = await collect_events_to_json(event_generator)
        return {"events": events}

    except HTTPException:
        raise
    except Exception as e:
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
    try:
        user_settings, agent = await _init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=id,
        )

        sub_agent = await agent.get_sub_agent(subagent_id)

        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        conversation_id, message_id = extract_client_ids(request)

        # Ensure conversation exists (race-safe under concurrent first writes).
        session_ctx = getattr(request, "session_context", None) or {}
        await _ensure_conversation_exists(
            conversation_id=conversation_id,
            current_user=current_user,
            agent_id=id,
            metadata={
                "auto_created": True,
                "first_message_at": datetime.now(timezone.utc).isoformat(),
                "source": session_ctx.get("source", "playground"),
                "direct_sub_agent": True,
                "sub_agent_id": subagent_id,
            },
        )

        general_settings = user_settings.get("general", {})
        if request.reasoning_effort is None:
            settings_effort = general_settings.get("reasoningEffort")
            if settings_effort is not None:
                request.reasoning_effort = settings_effort
        if request.reasoning_summary is None:
            settings_summary = general_settings.get("reasoningSummary")
            if settings_summary is not None:
                request.reasoning_summary = settings_summary

        kwargs = _build_runtime_kwargs(
            request,
            additional_overrides=["max_turns", "max_reflection_attempts"],
            include_llm_overrides=True,
        )

        personalization_data = _extract_personalization(user_settings)
        if personalization_data is not None:
            set_personalization(personalization_data)

        # Prime the streaming middleware's per-tenant artifact-type cache.
        try:
            await refresh_tenant_artifact_types(current_user.tenant_name)
        except Exception as exc:  # noqa: BLE001 — degradation, not a request failure
            logger.warning(f"Failed to prime artifact-type cache for tenant {current_user.tenant_name!r}: {exc}")

        initial_seq, user_profile, prompt_configs = await asyncio.gather(
            _reserve_seq_and_persist_user_message(
                conversation_id=conversation_id,
                message_id=message_id,
                content=request.message,
                log_label="direct sub-agent",
                turn_input=build_turn_input_artifact(request.message),
            ),
            _fetch_user_profile(),
            _load_prompt_configs(current_user.auth0_user_id),
        )
        _persisted_conversation_id = conversation_id

        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            client_timezone=getattr(request, "client_timezone", None),
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=getattr(request, "session_context", None),
        )

        event_generator = sub_agent.run(
            input=request.message,
            stream=request.stream,
            verbose=request.verbose,
            conversation_id=conversation_id,
            message_id=message_id,
            # Canonical history is rebuilt server-side from persisted parts.
            conversation_history=[],
            initial_seq=initial_seq,
            request_context=request_context,
            **kwargs,
        )

        # Return streaming or collected response based on user preference
        if request.stream:
            if not await try_acquire_sse_slot():
                raise HTTPException(status_code=503, detail="Server at streaming capacity")
            try:
                _execution_handed_off = True
                return create_sse_response(event_generator)
            except Exception:
                release_sse_slot()
                raise
        else:
            events = await collect_events_to_json(event_generator)
            _execution_handed_off = True
            return {"events": events}
    except HTTPException as http_exc:
        if _persisted_conversation_id:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(http_exc).__name__,
                error_message=http_exc.detail or str(http_exc),
            )
        raise
    except Exception as e:
        logger.exception("Error running sub-agent")
        if _persisted_conversation_id and not _execution_handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
            )
        raise HTTPException(status_code=500, detail="Internal error") from e


# =============================================================================
# CONVERSATION TITLE ENDPOINTS
# =============================================================================


@router.get("/conversations/{conversation_id}/title")
async def get_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get the title for a specific conversation."""
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        title = await title_service.get_title(conversation_id)
        if title is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Conversation title not found for {conversation_id}."
                    " Title may still be generating or generation failed."
                ),
            )
        return {"conversation_id": conversation_id, "title": title}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error getting conversation title for %s", conversation_id)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/conversations/titles")
async def get_all_conversation_titles(current_user: Auth0User = Depends(get_current_user)):
    """Get all conversation titles (database-backed)."""
    try:
        # Fetch from database
        conversations = await ConversationService.list_conversations(
            user_id=current_user.auth0_user_id,
            limit=1000,
            offset=0,
        )

        # Return as dict keyed by conversation_id
        titles = {conv.conversation_id: conv.title or "New Conversation" for conv in conversations}
        return {"titles": titles}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error getting conversation titles")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/conversations", response_model=ConversationListResponse)
async def list_conversations(
    limit: int = Query(50, ge=1, le=100, description="Number of conversations to return"),
    offset: int = Query(0, ge=0, description="Number of conversations to skip"),
    agent_id: str | None = Query(None, description="Filter by agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """List conversations with pagination for sidebar display."""
    try:
        conversations = await ConversationService.list_conversations(
            user_id=current_user.auth0_user_id,
            limit=limit,
            offset=offset,
            agent_id=agent_id,
        )

        # Convert to response format
        conversation_summaries = [_to_conversation_summary(conv) for conv in conversations]

        return ConversationListResponse(
            conversations=conversation_summaries,
            total=len(conversation_summaries),
            limit=limit,
            offset=offset,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error listing conversations")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/conversations/{conversation_id}", response_model=FullConversationResponse)
async def get_full_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get a full conversation with all messages."""
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        # Get conversation metadata
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation not found: {conversation_id}",
            )

        parts = await ConversationService.get_conversation_parts(conversation_id)

        conversation_summary = _to_conversation_summary(conversation)

        message_summaries = [
            MessageSummary(
                message_id=p.part_id,
                conversation_id=p.conversation_id,
                role="assistant" if p.part_type == "agent" else p.part_type,
                content=p.content or "",
                tool_calls=None,
                timestamp=p.started_at.isoformat() if p.started_at else "",
            )
            for p in parts
            if p.part_type in ("user", "agent")
        ]

        return FullConversationResponse(
            conversation=conversation_summary,
            messages=message_summaries,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error getting conversation %s", conversation_id)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.put("/conversations/{conversation_id}/title")
async def update_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    title_data: dict[str, str] | None = None,
    current_user: Auth0User = Depends(get_current_user),
):
    """Update the title for a specific conversation."""
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        if not title_data or "title" not in title_data:
            raise HTTPException(status_code=400, detail="Title is required")

        new_title = title_data["title"].strip()
        if not new_title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")

        # Persist to database
        await ConversationService.update_conversation(conversation_id, title=new_title)

        # Update in-memory cache
        await title_service.set_title(conversation_id, new_title)

        return {"conversation_id": conversation_id, "title": new_title}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error updating conversation title")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/conversations/{conversation_id}/title/generate")
async def generate_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    body: dict[str, Any] | None = None,
    current_user: Auth0User = Depends(get_current_user),
):
    """Generate (or regenerate) a title for a conversation using a provided seed message.

    Body:
      - seed_message: str (required) The message content to base the title on
      - force: bool (optional) Regenerate even if a title already exists
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        seed_message = None
        force = False
        if body:
            seed_message = body.get("seed_message")
            force = bool(body.get("force", False))

        if not seed_message or not str(seed_message).strip():
            raise HTTPException(status_code=400, detail="'seed_message' is required")

        if not force:
            existing = await title_service.get_title(conversation_id)
            if existing is not None:
                return {"conversation_id": conversation_id, "title": existing}

        title = await title_service.generate_title(str(seed_message), conversation_id)
        if not title:
            raise HTTPException(status_code=500, detail="Title generation failed")

        logger.info(f"Generated title for {conversation_id}: '{title}'")
        return {"conversation_id": conversation_id, "title": title}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error generating conversation title for %s", conversation_id)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/{id}/conversations/{conversation_id}/compress")
async def compress_conversation_history(
    id: str = Path(..., description="The agent ID"),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Compress (summarize) conversation history on-demand.

    This endpoint:
    1. Loads full conversation from database
    2. Applies memory management (system + persisted summary + recent N messages)
    3. Streams the compression process as SSE events
    4. Shows user what the agent will see going forward

    Full timeline history remains unchanged in conversation_parts.
    The compact model-context checkpoint is persisted in conversation metadata.
    """
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
    )

    async def compress_stream():
        call_id = f"compress_{conversation_id}"
        ctx = ExecutionContext(call_id=call_id)
        try:
            # Get agent
            agent = await get_agent_by_id(id)

            # Emit start event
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

            # Load conversation history from conversation_parts
            from framework.agents.agent import Agent

            result = await Agent._rebuild_llm_history_from_parts(
                conversation_id,
                parent_call_id=None,
                include_seq_map=True,
            )
            message_dicts, seq_map = result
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
                content="Applying memory management...",
                seq=ctx.next_seq(),
            )

            pruned = await memory_manager.manage_conversation_history(
                message_dicts,
                conversation_id=conversation_id,
                seq_map=seq_map,
                persist_checkpoint=True,
                force_refresh_summary=True,
            )
            checkpoint = await ConversationService.get_memory_checkpoint(conversation_id)

            summary_msg = next(
                (m for m in pruned if "<conversation_summary>" in m.get("content", "")),
                None,
            )

            # Emit success with details
            result = {
                "conversation_id": conversation_id,
                "original_message_count": len(message_dicts),
                "compressed_message_count": len(pruned),
                "summary_created": summary_msg is not None,
                "summary_text": summary_msg.get("content") if summary_msg else None,
                "messages_dropped": len(message_dicts) - len(pruned),
                "checkpoint_persisted": isinstance(checkpoint, dict),
                "checkpoint_covered_until_seq": (
                    checkpoint.get("covered_until_seq") if isinstance(checkpoint, dict) else None
                ),
                "checkpoint_updated_at": (checkpoint.get("updated_at") if isinstance(checkpoint, dict) else None),
            }

            yield Event.delta(
                call_id=call_id,
                content=result,
                seq=ctx.next_seq(),
            )

            # Emit end event
            yield Event.end(
                call_id=call_id,
                result=result,
                seq=ctx.next_seq(),
            )

        except Exception as e:  # noqa: BLE001 — SSE generator must yield error event, not crash
            logger.error(f"Error compressing conversation {conversation_id}: {e}", exc_info=True)
            yield Event.error(
                call_id=call_id,
                error_message=str(e),
                error_type=type(e).__name__,
                seq=ctx.next_seq(),
            )

    if not await try_acquire_sse_slot():
        raise HTTPException(status_code=503, detail="Server at streaming capacity")
    try:
        return create_sse_response(compress_stream())
    except Exception:
        release_sse_slot()
        raise
