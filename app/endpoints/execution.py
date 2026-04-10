# pyright: reportArgumentType=false
"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from app.endpoints.shared import (
    BaseAgentRequest,
    SubAgentCallRequest,
    ToolCallRequest,
    collect_events_to_json,
    get_agent_by_id,
    logger,
)
from app.execution.attachments import (
    format_message_with_attachments,
    gather_attachment_contents,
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
from framework.context.engine import global_context_registry
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import set_personalization
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.memory.sleep_time import schedule_memory_creation
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.models.enums import FileType
from framework.models.executable import Event, EventMetadata, ExecutionContext
from framework.prompts.context_aggregation import build_llm_input_with_context_tags, build_turn_input_artifact
from framework.services.access_control_service import require_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.conversation_title_service import ConversationTitleService
from framework.services.settings_service import get_settings_service
from framework.utils.async_tasks import fire_and_forget

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_call_id,
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_ids,
)
from framework.utils.sse import create_sse_response, release_sse_slot, try_acquire_sse_slot
from framework.vision import get_default_vision_model

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
)
security = HTTPBearer(auto_error=False)

# Initialize title service - will get LLM service from registry when needed
title_service = ConversationTitleService()

# Constants
IMAGE_FILE_TYPES = {
    FileType.JPG.value,
    FileType.JPEG.value,
    FileType.PNG.value,
    FileType.WEBP.value,
}


def _update_vision_message_text(vision_parts: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Update or insert the text part in a vision message parts list.

    Args:
        vision_parts: List of vision message parts (text, image_url, etc.)
        text: The text content to set

    Returns:
        Updated list with the text part replaced or inserted at the beginning
    """
    updated_parts: list[dict[str, Any]] = []
    text_part_updated = False
    for part in vision_parts:
        if isinstance(part, dict) and part.get("type") == "text" and not text_part_updated:
            updated_parts.append({"type": "text", "text": text})
            text_part_updated = True
        else:
            updated_parts.append(part)
    if not text_part_updated:
        updated_parts.insert(0, {"type": "text", "text": text})
    return updated_parts


async def _load_user_settings(user_id: str) -> dict[str, Any]:
    """Load merged user settings as a dictionary."""
    settings_service = await get_settings_service()
    settings = await settings_service.get_settings(user_id=user_id)
    return settings if isinstance(settings, dict) else {}


def _extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract personalization data from user settings, or None if absent."""
    personalization = user_settings.get("personalization")
    if not isinstance(personalization, dict):
        return None
    return {
        "baseStyleTone": personalization.get("baseStyleTone", "default"),
        "customInstructions": personalization.get("customInstructions", ""),
        "aboutUser": personalization.get("aboutUser", ""),
    }


_user_profile_cache: dict[str, tuple[dict[str, Any], float]] = {}
_USER_PROFILE_CACHE_TTL_SEC = 300
_USER_PROFILE_CACHE_MAX_ENTRIES = 500


async def _fetch_user_profile() -> dict[str, Any]:
    """Fetch title, department, and manager status from core API (cached 5min per tenant+user)."""
    import time

    from framework.context.tool_context import get_bearer_token, get_tenant_id, get_user_id

    user_id = get_user_id()
    tenant_id = get_tenant_id()
    cache_key = f"{tenant_id}:{user_id}" if tenant_id and user_id else user_id

    if cache_key:
        cached = _user_profile_cache.get(cache_key)
        if cached is not None:
            profile, cached_at = cached
            if time.time() - cached_at < _USER_PROFILE_CACHE_TTL_SEC:
                return dict(profile)
            del _user_profile_cache[cache_key]

    try:
        from tools.graphql.client_singleton import get_graphql_client

        client = await get_graphql_client()
        if client is None:
            return {}
        data = await client.execute(
            "MeProfile",
            "query MeProfile { me { title department managedReps { userId } } }",
            bearer_token_override=get_bearer_token(),
        )
        me = (data or {}).get("me") if isinstance(data, dict) else None
        if not isinstance(me, dict):
            return {}
        profile: dict[str, Any] = {}
        for key in ("title", "department"):
            val = me.get(key)
            if isinstance(val, str) and val.strip():
                profile[key] = val.strip()
        managed_reps = me.get("managedReps")
        if isinstance(managed_reps, list) and len(managed_reps) > 0:
            profile["is_manager"] = True

        if cache_key:
            if len(_user_profile_cache) >= _USER_PROFILE_CACHE_MAX_ENTRIES:
                # Evict oldest half by insertion order instead of clearing
                # all entries (which would thrash other tenants' caches).
                to_evict = list(_user_profile_cache.keys())[: _USER_PROFILE_CACHE_MAX_ENTRIES // 2]
                for k in to_evict:
                    del _user_profile_cache[k]
            _user_profile_cache[cache_key] = (profile, time.time())
        return profile
    except Exception:  # noqa: BLE001 — best-effort GraphQL fetch; any failure returns empty
        logger.debug("Failed to load user profile", exc_info=True)
        return {}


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


def _render_page_context(data: dict[str, Any]) -> str | None:
    """Render the 'page' session context key into an XML-ish prompt block."""
    page_id = data.get("page_id")
    if not isinstance(page_id, str) or not page_id.strip():
        return None

    page_label = data.get("page_label", page_id)
    lines: list[str] = ["<page_context>"]
    lines.append(f"  page: {page_label} ({page_id})")

    route = data.get("route")
    if isinstance(route, dict):
        path = route.get("path", "")
        query = route.get("query")
        if isinstance(query, dict) and query:
            qs = "&".join(f"{k}={v}" for k, v in query.items())
            lines.append(f"  route: {path}?{qs}")
        elif path:
            lines.append(f"  route: {path}")

    docs_url = data.get("docs_url")
    if isinstance(docs_url, str) and docs_url.strip():
        lines.append(f"  docs: {docs_url.strip()}")

    llm_context = data.get("llm_context")
    if isinstance(llm_context, str) and llm_context.strip():
        lines.append("")
        lines.append(f"  {llm_context.strip()}")

    visible_data = data.get("data")
    if isinstance(visible_data, dict) and visible_data:
        lines.append("")
        lines.append("  <visible_data>")
        for key, value in visible_data.items():
            if isinstance(value, list):
                lines.append(f"    {key}: {', '.join(str(v) for v in value)}")
            else:
                lines.append(f"    {key}: {value}")
        lines.append("  </visible_data>")

    lines.append("</page_context>")
    return "\n".join(lines)


def _build_request_context(
    *,
    current_user: Auth0User,
    user_settings: dict[str, Any],
    client_timezone: str | None,
    user_profile: dict[str, Any] | None = None,
    session_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build per-request context used for system prompt injection.

    Does NOT call set_personalization(); callers that need the contextvar
    for context-block building must call it explicitly before build_blocks().
    """
    request_context: dict[str, Any] = {
        "user_name": current_user.name,
        "user_email": current_user.email,
        "user_company": current_user.tenant_name,
        "user_timezone": client_timezone,
    }

    if isinstance(user_profile, dict):
        if user_profile.get("title"):
            request_context["user_title"] = user_profile["title"]
        if user_profile.get("department"):
            request_context["user_department"] = user_profile["department"]
        if user_profile.get("is_manager"):
            request_context["user_is_manager"] = True

    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        request_context["personalization"] = personalization_data

    model_settings = user_settings.get("model", {})
    sub_agent_model = model_settings.get("subAgentModel")
    if sub_agent_model is not None:
        request_context["sub_agent_model"] = sub_agent_model
    sub_agent_reasoning_effort = model_settings.get("subAgentReasoningEffort")
    if sub_agent_reasoning_effort is not None:
        request_context["sub_agent_reasoning_effort"] = sub_agent_reasoning_effort

    prompt_configurations = user_settings.get("prompt_configurations")
    if isinstance(prompt_configurations, dict):
        request_context["prompt_configurations"] = prompt_configurations

    if isinstance(session_context, dict) and session_context:
        page_data = session_context.get("page")
        if isinstance(page_data, dict):
            rendered = _render_page_context(page_data)
            if rendered:
                request_context.setdefault("runtime_prompt_blocks", {})["page"] = rendered

    return request_context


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

            results = await asyncio.gather(
                *(
                    link_attachment_to_part(file_id, message_id, conversation_id=conversation_id)
                    for file_id in attachment_ids
                ),
                return_exceptions=True,
            )
            for file_id, result in zip(attachment_ids, results, strict=True):
                if isinstance(result, Exception):
                    logger.error(
                        "Failed to link attachment file_id=%s to message_id=%s: %s",
                        file_id,
                        message_id,
                        result,
                    )
    except Exception as e:
        logger.error(
            "Failed to persist %s user message conversation_id=%s message_id=%s error=%s",
            log_label,
            conversation_id,
            message_id,
            e,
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
            pass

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
        logger.debug("Checkpoint window check failed: %s", e)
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
        from framework.services.execution_service import ExecutionService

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
        logger.error("Failed to persist error for conversation_id=%s: %s", conversation_id, e)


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

    await global_context_registry.build_blocks(MAIN_AGENT_NAME)
    return {"status": "ok"}


# =============================================================================
# AGENT EXECUTION
# =============================================================================


@router.post("/{agent_id}/chat")
async def chat_with_agent(
    request: BaseAgentRequest,
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """
    Execute an agent with the given message (tenant-scoped with bearer token).

    Requires authentication. Bearer token is propagated to tools that need user context.
    """
    # Streaming and non-streaming paths share most prep logic
    _persisted_conversation_id: str | None = None
    _execution_handed_off = False
    try:
        user_settings, agent = await _init_authenticated_request(
            current_user=current_user,
            credentials=credentials,
            agent_id=agent_id,
        )

        # Apply user defaults from DB settings (only when request doesn't override)
        if not request.model_override and (selected_model := user_settings.get("model", {}).get("selectedModel")):
            request.model_override = selected_model
        general_settings = user_settings.get("general", {})
        if request.reasoning_effort is None:
            settings_effort = general_settings.get("reasoningEffort")
            if settings_effort is not None:
                request.reasoning_effort = settings_effort
        if request.reasoning_summary is None:
            settings_summary = general_settings.get("reasoningSummary")
            if settings_summary is not None:
                request.reasoning_summary = settings_summary
        conversation_id, message_id = extract_client_ids(request)

        # Set personalization contextvar early so context blocks can read it
        # during the parallel gather below.
        personalization_data = _extract_personalization(user_settings)
        if personalization_data is not None:
            set_personalization(personalization_data)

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
                agent_id=agent_id,
                agent_config=agent_config,
                metadata=conv_metadata,
            )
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
                    return is_new, history, seq_map
                except ValueError as e:
                    logger.warning(
                        "Skipping canonical history for conversation '%s' due to integrity validation: %s",
                        conversation_id,
                        e,
                    )
            return is_new, [], None

        async def _resolve_context_refs():
            try:
                if not request.context_refs:
                    return []
                return await resolve_entities(request.context_refs)
            except Exception as e:  # noqa: BLE001 — non-fatal; entity resolution can fail for many reasons
                logger.warning("Context reference resolution failed (non-fatal): %s", e)
                return []

        async def _search_kb():
            if not request.knowledge_base_ids:
                return None
            try:
                search_result = await search_knowledge_bases_by_ids(
                    query=request.message,
                    kb_ids=request.knowledge_base_ids,
                    limit=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=False,
                )
                if search_result.get("results") and search_result["total_results"] > 0:
                    return search_result
            except Exception as e:  # noqa: BLE001 — non-fatal; vector DB can raise varied errors
                logger.warning("Knowledge base search failed (non-fatal): %s", e)
            return None

        async def _fetch_attachments():
            try:
                return await gather_attachment_contents(request.attachment_ids)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        (
            conv_history_result,
            file_contents,
            all_entities,
            kb_results,
            context_blocks_snapshot,
            user_profile,
        ) = await asyncio.gather(
            _ensure_and_rebuild_history(),
            _fetch_attachments(),
            _resolve_context_refs(),
            _search_kb(),
            global_context_registry.build_blocks(agent.name),
            _fetch_user_profile(),
        )

        is_new_conversation, conversation_history, conversation_history_seq_map = conv_history_result

        if request.attachment_ids and not file_contents:
            raise HTTPException(status_code=400, detail="No valid attachments found")

        llm_input = request.message
        vision_message_parts = None

        # Auto-select vision model if images present
        has_images = any(fc.get("metadata", {}).get("file_type") in IMAGE_FILE_TYPES for fc in file_contents)
        if has_images and not request.model_override:
            request.model_override = get_default_vision_model()

        # Format message with attachments
        if file_contents:
            llm_input, vision_message_parts = format_message_with_attachments(
                message=request.message,
                file_contents=file_contents,
                model_override=request.model_override,
                image_detail=request.image_detail,
                has_images=has_images,
            )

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

        updated_vision_parts = None
        if vision_message_parts:
            updated_vision_parts = _update_vision_message_text(
                vision_message_parts,
                llm_input,
            )
        persisted_turn_input = build_turn_input_artifact(
            updated_vision_parts if updated_vision_parts is not None else llm_input
        )

        # Token validation is intentionally omitted here — the LLM API itself
        # rejects context-too-large requests, and the error propagates through
        # the SSE error handler to the client.  Removing the pre-check eliminates
        # 50-200ms of synchronous litellm.token_counter() on the critical path.

        kwargs = _build_runtime_kwargs(
            request,
            additional_overrides=["max_turns", "max_reflection_attempts", "selected_tools"],
            include_capability_overrides=True,
            include_llm_overrides=True,
        )

        # Prepare input
        agent_input = llm_input
        if updated_vision_parts:
            conversation_history.append({"role": "user", "content": updated_vision_parts})
            if conversation_history_seq_map is not None:
                conversation_history_seq_map.append(None)
        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            client_timezone=getattr(request, "client_timezone", None),
            user_profile=user_profile,
            session_context=getattr(request, "session_context", None),
        )
        if context_blocks_snapshot:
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
                _execution_handed_off = True
                return create_sse_response(event_generator)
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
        logger.exception("Error chatting with agent")
        if _persisted_conversation_id and not _execution_handed_off:
            await _persist_error_assistant_message(
                _persisted_conversation_id,
                error_type=type(e).__name__,
                error_message=str(e),
            )
        raise HTTPException(status_code=500, detail="Internal error") from e


# =============================================================================
# TOOL EXECUTION
# =============================================================================


@router.post("/{agent_id}/tools/{tool_id}/run", name="run_tool")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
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

        agent = await get_agent_by_id(agent_id)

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
                    logger.debug("Sub-agent load failed during tool lookup: %s", sub_agent)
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


@router.post("/{agent_id}/subagents/{subagent_id}/run", name="run_sub_agent")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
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
            agent_id=agent_id,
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
            agent_id=agent_id,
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

        initial_seq, user_profile = await asyncio.gather(
            _reserve_seq_and_persist_user_message(
                conversation_id=conversation_id,
                message_id=message_id,
                content=request.message,
                log_label="direct sub-agent",
                turn_input=build_turn_input_artifact(request.message),
            ),
            _fetch_user_profile(),
        )
        _persisted_conversation_id = conversation_id

        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            client_timezone=getattr(request, "client_timezone", None),
            user_profile=user_profile,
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


@router.post("/{agent_id}/conversations/{conversation_id}/compress")
async def compress_conversation_history(
    agent_id: str = Path(..., description="The agent ID"),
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
            agent = await get_agent_by_id(agent_id)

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
            logger.error("Error compressing conversation %s: %s", conversation_id, e, exc_info=True)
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
