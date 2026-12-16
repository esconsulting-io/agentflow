"""Chat-run preparation: pre-LLM gather, prompt-block preload, user-message
persistence, context-loading warnings, and history rebuild for agent chat."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import datetime
import time
from typing import Any, Literal, NamedTuple

from fastapi import HTTPException

from app.api_errors import ApiError
from app.conversations import root_turn
from app.conversations.failed_turn_retry import admit_failed_turn_retry
from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from app.endpoints.chat_configuration_events import load_regenerated_root_agent_event_best_effort
from app.endpoints.chat_message_persistence import _build_persisted_turn_input, reserve_seq_and_persist_user_message
from app.endpoints.chat_preparation_progress import PreparationProgress, _emit_preparation_timing
from app.endpoints.context_loading_warnings import ContextLoadingWarning, ContextLoadingWarningSource
from app.endpoints.shared import (
    BaseAgentRequest,
    _add_memory_recall_to_turn,
    logger,
    prompt_block_payloads_for_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework import conversation_part_store
from framework.agent_lab.tool_behavior import apply_lab_tool_behavior
from framework.agents.conversation_system_prompts import (
    core_memory_withdrawal_revision,
    load_conversation_system_prompt,
    prompt_configuration_digest,
    request_scope_digest,
    system_prompt_scope,
)
from framework.agents.prompt_composition import (
    _prompt_config_for_agent,
    compose_candidate_blocks,
    load_turn_prompt_configs,
)
from framework.agents.root_history import rebuild_root_history, root_history_checkpoint
from framework.chat_runs import agent_chat_runtime
from framework.chat_runs.agent_chat_runtime import conversation_run_freshness
from framework.context.attached_document import attached_document
from framework.context.entity_resolvers import (
    ResolvedMention,
    UnavailableContextRef,
    UnavailableReason,
    resolve_entities,
)
from framework.context.tool_context import (
    bind_goal_mode_active,
    ensure_request_cache,
    get_knowledge_base_scope,
    get_tools,
    resolve_interactive_client,
    set_conversation_id,
    set_conversation_metadata,
    set_tools,
)
from framework.context.turn_input import build_turn_input_artifact
from framework.context_aggregation import build_llm_input_with_context_tags
from framework.conversation_management.conversation_service import ConversationService
from framework.conversations.conversation_records import format_conversation_recall_best_effort
from framework.database.base import (
    EXPERIMENT_ORIGIN_TYPE,
    USER_VISIBLE_CHAT_ORIGIN_TYPES,
    WORKFLOW_CHAT_ORIGIN_TYPE,
    ConversationData,
    ConversationPartData,
    ConversationTruncationBlocked,
    PromptBlockDefinition,
)
from framework.database.connection import get_database
from framework.database.conversation_store import ConversationStore
from framework.error_codes import ErrorCode
from framework.evals.actor import eval_actor_email, eval_actor_name
from framework.evals.context import eval_environment_prompt_catalog_scope
from framework.evals.reference import eval_environment_guidance, eval_environment_timezone
from framework.execution.request_preparation import build_request_context, fetch_user_profile, render_local_date_context
from framework.execution.runtime_context import RuntimeContext, StoredSystemPrompt
from framework.execution_contract import NON_INTERACTIVE_ORIGIN_TYPES
from framework.file_inputs.user_content import build_user_content
from framework.goal_runs.goal_service import GoalService
from framework.goals.metadata import GOAL_METADATA_ACTIVE_ID_KEY, GOAL_METADATA_ACTIVE_STATUS_KEY
from framework.goals.models import GOAL_ACTIVE_STATUSES, GoalSnapshot
from framework.goals.turn_context import (
    GOAL_MODE_PROMPT_BLOCK_NAME,
    add_goal_prompt_blocks,
)
from framework.knowledge.automatic_search import automatic_knowledge_search
from framework.knowledge.kb_retrieval_options import RetrievalOptions, resolve_agent_retrieval_options
from framework.knowledge.query_media import build_retrieval_query_text
from framework.knowledge.search_models import ConversationHistoryMessage
from framework.llm.tenant_resolution import resolve_vision_model
from framework.memory.auto_recall import (
    AutoRecallOutcome,
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from framework.memory.recall import build_archival_recall_items
from framework.memory_policy import MemoryPolicy
from framework.model_requests.message_seq import without_input_seq
from framework.observability import runtime_events
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import set_agent_id, set_agent_name
from framework.personalization import response_preferences_override_block
from framework.prompts.block_registry import CONTEXT_BLOCKS_TIMEOUT_SECONDS, prompt_block_registry
from framework.prompts.block_selection import filter_db_prompt_blocks_for_agent, registered_prompt_block_overrides
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    PromptBlockRowsLoadError,
    build_registered_prompt_blocks,
    load_db_prompt_blocks,
    runtime_db_prompt_blocks,
)
from framework.prompts.runtime_blocks import (
    add_prompt_block_groups_to_request_context,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
)
from framework.prompts.settings_authoring import settings_authoring_block
from framework.prompts.user_templates import (
    render_prompt_block_templates,
    render_runtime_prompt_block_bodies,
)
from framework.settings.settings_service import get_settings_service
from framework.utils.async_tasks import fire_and_forget
from framework.utils.inline_prompt_block import InlinePromptBlock
from framework.utils.json_types import JsonObject
from framework.utils.prompt_errors import PromptBlockContractError
from framework.utils.retrieval_mode import RetrievalMode, resolve_retrieval_mode, validate_retrieval_tool_access
from framework.vision.content_parts import extract_text_from_content
from framework.vision.file_status import is_ready_vision_file
from framework.vision.image_parts import count_attachment_images
from framework.vision.slide_selection import build_automatic_slide_context

# Per-task timeouts for the parallel pre-LLM gather. Critical tasks
# (conversation history, attachments) have no timeout; enrichment tasks
# degrade gracefully on timeout so the request proceeds without them.
_GATHER_TIMEOUT_CONTEXT_REFS = 8.0


GATHER_TIMEOUT_KB_SEARCH = 10.0


GATHER_TIMEOUT_CONTEXT_BLOCKS = CONTEXT_BLOCKS_TIMEOUT_SECONDS
_SUB_AGENT_PROMPT_BLOCK_WARM_CONCURRENCY = 5


_GATHER_TIMEOUT_ARCHIVAL_RECALL = 5.0


_GATHER_TIMEOUT_CONVERSATION_RECALL = 5.0


_GATHER_TIMEOUT_USER_PROFILE = 5.0

_GATHER_TIMEOUT_AUTO_SKIP_PENDING_QUESTIONS = 2.0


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
        runtime_events.log_chat_preparation_optional_task_timeout(logger, label, timeout_sec)
        return _GatherOutcome(default, True)


async def _with_required_timeout(coro, timeout_sec: float, label: str):
    """Run a required pre-LLM dependency with a timeout."""
    try:
        return await asyncio.wait_for(coro, timeout=timeout_sec)
    except asyncio.TimeoutError as exc:
        runtime_events.log_chat_preparation_required_task_timeout(logger, label, timeout_sec)
        raise ApiError(
            504, ErrorCode.CHAT_PREPARATION_TIMEOUT, f"Required preparation step timed out: {label}"
        ) from exc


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


async def _load_child_sub_agents(parent_agent: Any) -> list[tuple[str, Any]]:
    try:
        sub_agent_ids = list(parent_agent.list_sub_agent_ids())
    except AttributeError:
        return []
    if not sub_agent_ids:
        return []

    load_semaphore = asyncio.Semaphore(_SUB_AGENT_PROMPT_BLOCK_WARM_CONCURRENCY)

    async def _load_one(sub_agent_id: str) -> Any:
        async with load_semaphore:
            return await parent_agent.get_sub_agent(sub_agent_id)

    results = await _with_timeout(
        asyncio.gather(
            *(_load_one(sub_agent_id) for sub_agent_id in sub_agent_ids),
            return_exceptions=True,
        ),
        GATHER_TIMEOUT_CONTEXT_BLOCKS,
        [],
        "sub_agent_prompt_block_agent_load",
    )
    loaded: list[tuple[str, Any]] = []
    for sub_agent_id, result in zip(sub_agent_ids, results, strict=False):
        if isinstance(result, BaseException):
            runtime_events.log_chat_prompt_preload_sub_agent_load_failed(logger, sub_agent_id, str(result), result)
            continue
        if result is not None:
            loaded.append((sub_agent_id, result))
    return loaded


async def _warm_sub_agent_prompt_blocks(
    parent_agent: Any,
    db_prompt_blocks: list[PromptBlockDefinition],
    *,
    eval_environment: str | None,
    is_evaluation: bool = False,
    user_timezone: str | None = None,
) -> None:
    """Warm the prompt-block registry for this agent's sub-agents.

    A sub-agent cannot reuse the root's prepared blocks — ``for_child_agent``
    strips them, because a sub-agent has its own assigned set — and nothing
    prebuilds a context snapshot keyed for it. So the first delegated call
    builds its blocks inline, serially, inside the tool-call loop. Cold, that
    build is slow enough that ``prepare_request_context`` already wraps it in
    a two-second timeout.

    This runs the preloadable subset of those builds ahead of time so the
    registry and its Redis-backed invalidation markers are warm by the time the
    sub-agent is reached. It is deliberately fire-and-forget, and deliberately
    started *after* preparation has finished its own reads: each tenant has a
    small connection pool by design, so warming alongside preparation would put
    background block builders in the same five-slot queue as the reads on the
    critical path to the first token. A sub-agent cannot be invoked until the
    root model has returned a tool call, so there is ample time either way.

    If warming has not finished — or fails — the sub-agent builds its blocks
    exactly as it does today.

    Warming the registry rather than prebuilding snapshots is what keeps that
    fallback intact: ``prepare_request_context`` treats a ``None`` snapshot as
    "the endpoint tried and failed, do not retry", so publishing a snapshot for
    a build that timed out would leave the sub-agent with *no* blocks at all.
    """
    sub_agents = await _load_child_sub_agents(parent_agent)
    warmup_semaphore = asyncio.Semaphore(_SUB_AGENT_PROMPT_BLOCK_WARM_CONCURRENCY)

    async def _warm_one(sub_agent: Any) -> tuple[Any, list[PromptBlockDefinition]]:
        async with warmup_semaphore:
            return await _build_prompt_block_sources_for_agent(
                sub_agent,
                prompt_configs={},
                preload_only=True,
                label=f"sub_agent_prompt_block_warm:{sub_agent.name}",
                db_prompt_blocks=db_prompt_blocks,
                eval_environment=eval_environment,
                is_evaluation=is_evaluation,
                user_timezone=user_timezone,
            )

    # ``return_exceptions`` so one sub-agent with a broken prompt-block contract
    # does not stop its siblings. Report the failures here because gathered
    # exceptions do not surface to ``fire_and_forget``.
    results = await asyncio.gather(
        *(_warm_one(sub_agent) for _sub_agent_id, sub_agent in sub_agents),
        return_exceptions=True,
    )
    for (sub_agent_id, _sub_agent), result in zip(sub_agents, results, strict=False):
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            runtime_events.log_chat_prompt_preload_sub_agent_warm_failed(logger, sub_agent_id, str(result), result)


async def _build_prompt_block_sources_for_agent(
    agent: Any,
    *,
    prompt_configs: Any,
    preload_only: bool,
    label: str,
    db_prompt_blocks: list[PromptBlockDefinition] | None = None,
    eval_environment: str | None = None,
    is_evaluation: bool = False,
    user_timezone: str | None = None,
    renders_system_prompt: bool = False,
) -> tuple[Any, list[PromptBlockDefinition]]:
    """Build the agent's registered dynamic prompt blocks for one request.

    A request that renders the conversation's system prompt (``renders_system_prompt``) builds every block and
    fails on any block failure or timeout, because its system prompt is stored for the whole conversation. Any
    other chat request builds only user-placed blocks, and their failures degrade with a model warning.
    """
    if getattr(agent, "_db_agent_id", None):
        set_agent_id(agent._db_agent_id)
    set_agent_name(agent.name)
    prompt_config = None if preload_only else _prompt_config_for_agent(prompt_configs, agent)
    fallback_db_prompt_blocks = (
        filter_db_prompt_blocks_for_agent(
            db_prompt_blocks,
            agent.name,
            owner_agent_id=getattr(agent, "_db_agent_id", None),
            include_unavailable=True,
        )
        if db_prompt_blocks is not None
        else []
    )
    build_kwargs: dict[str, Any] = {
        "registry": prompt_block_registry,
        "preload_only": preload_only,
        "prompt_config": prompt_config if isinstance(prompt_config, dict) else None,
        "role": agent.role,
        "owner_agent_id": getattr(agent, "_db_agent_id", None),
        "user_timezone": user_timezone,
        "message": None if preload_only or renders_system_prompt else "user",
        "raise_on_error": renders_system_prompt,
    }
    if db_prompt_blocks is not None:
        build_kwargs["db_prompt_blocks"] = db_prompt_blocks
    if renders_system_prompt:
        with eval_environment_prompt_catalog_scope(eval_environment, is_evaluation=is_evaluation):
            return await _with_required_timeout(
                build_registered_prompt_blocks(agent.name, **build_kwargs),
                GATHER_TIMEOUT_CONTEXT_BLOCKS,
                label,
            )
    try:
        with eval_environment_prompt_catalog_scope(eval_environment, is_evaluation=is_evaluation):
            return await _with_timeout(
                build_registered_prompt_blocks(agent.name, **build_kwargs),
                GATHER_TIMEOUT_CONTEXT_BLOCKS,
                (None, fallback_db_prompt_blocks),
                label,
            )
    except (PromptBlockRowsLoadError, PromptBlockContractError):
        raise
    except Exception as exc:  # noqa: BLE001 - user-placed block failures degrade with a model warning
        runtime_events.log_chat_prompt_preload_failed(logger, agent.name, type(exc).__name__, exc_info=True)
        return None, fallback_db_prompt_blocks


def _conversation_start_prompt_snapshot_metadata(
    conversation_metadata: dict[str, Any],
    context_blocks_snapshot: Any,
) -> dict[str, str]:
    if not isinstance(context_blocks_snapshot, dict):
        return {}

    metadata = {}
    for name, value in context_blocks_snapshot.items():
        block = prompt_block_registry.get_block(name)
        key = block.snapshot_metadata_key if block is not None else None
        if (
            key is not None
            and key not in conversation_metadata
            and isinstance(value, str)
            and value
            and value == value.strip()
        ):
            metadata[key] = value
    return metadata


async def _persist_conversation_start_prompt_snapshots(
    *,
    conversation_id: str,
    metadata: dict[str, str],
) -> None:
    if not metadata:
        return

    try:
        db = await get_database()
        await ConversationStore(db).merge_conversation_metadata(conversation_id, metadata, preserve_existing=True)
    except Exception as exc:  # noqa: BLE001 - prompt snapshot persistence must not break chat preparation
        safe_increment("conversation_start_prompt_snapshot_persist_failed")
        runtime_events.log_chat_prompt_snapshot_persist_failed(logger, type(exc).__name__, exc_info=True)


class ContextResolutionOutcome(NamedTuple):
    entities: list[ResolvedMention]
    unavailable: list[UnavailableContextRef]
    warnings: list[ContextLoadingWarning]


class KnowledgeSearchOutcome(NamedTuple):
    results: dict[str, Any] | None
    warnings: list[ContextLoadingWarning]


def _all_context_refs_unavailable(
    context_refs: list[dict[str, Any]] | None, reason: UnavailableReason
) -> list[UnavailableContextRef]:
    """Mark every attached ref unavailable when resolution fails wholesale."""
    if context_refs is None:
        return []
    return [UnavailableContextRef.for_ref(ref, reason) for ref in context_refs]


async def _resolve_context_refs(
    context_refs: list[dict[str, Any]] | None,
    *,
    failure_label: str,
) -> ContextResolutionOutcome:
    requested_count = len(context_refs) if context_refs else None
    try:
        if not context_refs:
            return ContextResolutionOutcome([], [], [])
        resolution = await resolve_entities(context_refs, db=await get_database())
        return ContextResolutionOutcome(resolution.entities, resolution.unavailable, [])
    except Exception as e:  # noqa: BLE001 — non-fatal; entity resolution can fail for many reasons
        runtime_events.log_chat_context_refs_resolve_failed(logger, failure_label, type(e).__name__, exc_info=True)
        return ContextResolutionOutcome(
            [],
            _all_context_refs_unavailable(context_refs, "error"),
            [
                ContextLoadingWarning(
                    source="context_refs",
                    code="resolution_failed",
                    message="Selected context references could not be loaded for this turn.",
                    requested_count=requested_count,
                )
            ],
        )


async def search_knowledge_bases_best_effort(
    allowed_kb_ids: list[str] | None,
    *,
    message: str,
    model: str | None,
    retrieval_options: RetrievalOptions,
    conversation_history_for_rewrite: list[ConversationHistoryMessage] | None,
    failure_label: str,
    image_contents: list[JsonObject] | None = None,
) -> KnowledgeSearchOutcome:
    """Automatic KB search for a turn; a failed search or KB load becomes a context-loading warning."""
    if not allowed_kb_ids:
        return KnowledgeSearchOutcome(None, [])
    try:
        query = await build_retrieval_query_text(message, image_contents or [], model=model)
        search = await automatic_knowledge_search(
            kb_ids=allowed_kb_ids,
            query=query.text,
            options=retrieval_options,
            conversation_history=conversation_history_for_rewrite,
        )
    except HTTPException:
        # Surface user-facing search errors verbatim. The explicit re-raise
        # keeps the broad `except Exception` below from swallowing them as a
        # non-fatal warning.
        raise
    except Exception as e:  # noqa: BLE001 — non-fatal; vector DB can raise varied errors
        # Warn whenever a search fails, regardless of how the KBs were
        # selected. The agent's own configured KBs degrade just as silently
        # as an explicit request.knowledge_bases selection — without the
        # warning the model answers confidently with no retrieval.
        runtime_events.log_chat_knowledge_search_failed(logger, failure_label, type(e).__name__, exc_info=True)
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
    warnings: list[ContextLoadingWarning] = []
    if query.caption_failure is not None:
        warnings.append(
            ContextLoadingWarning(
                source="knowledge_bases",
                code="image_caption_failed",
                message=(
                    f"The attached images could not be described for knowledge-base search ({query.caption_failure}); "
                    "the search matched the message text only."
                ),
            )
        )
    if search.load_failures:
        warnings.append(
            ContextLoadingWarning(
                source="knowledge_bases",
                code="search_failed",
                message="Some knowledge bases could not be loaded for this turn.",
                requested_count=len(allowed_kb_ids),
            )
        )
    if search.results is not None and search.results["search_metadata"].get("errors"):
        warnings.append(
            ContextLoadingWarning(
                source="knowledge_bases",
                code="search_failed",
                message="Some knowledge bases could not be searched for this turn.",
                requested_count=len(allowed_kb_ids),
            )
        )
    return KnowledgeSearchOutcome(search.results, warnings)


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


def auto_recall_warnings(subject: str, outcome: AutoRecallOutcome[Any] | None) -> list[ContextLoadingWarning]:
    """The context-loading warning for an automatic recall that did not run; ``subject`` names what it searches."""
    if outcome is None or outcome.failure is None:
        return []
    if outcome.failure == "timed_out":
        return [
            ContextLoadingWarning(
                source="memory",
                code="recall_timeout",
                message=f"{subject} timed out before they could be searched for this turn.",
            )
        ]
    return [
        ContextLoadingWarning(
            source="memory", code="recall_failed", message=f"{subject} could not be searched for this turn."
        )
    ]


def context_loading_warning_block(warnings: list[ContextLoadingWarning]) -> str | None:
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
    message: str | None = None,
    kb_results: dict[str, Any] | None,
    kb_chunk_limit: int | None,
    file_contents: list[dict[str, Any]],
    all_entities: list[ResolvedMention],
    unavailable: list[UnavailableContextRef],
) -> tuple[str, dict[str, Any] | None]:
    """Build context-tagged text; ``request.model`` already accepts images (``_use_vision_model_for_images``)."""
    llm_input = message if message is not None else request.message
    user_turn_metadata: dict[str, Any] | None = None
    if kb_results or file_contents or all_entities or unavailable:
        kb_context = (
            {"kb_results": kb_results, "max_kb_results_per_kb": kb_chunk_limit} if kb_results is not None else {}
        )
        packed = build_llm_input_with_context_tags(
            message=llm_input,
            model=request.model,
            **kb_context,
            attachments=[attached_document(content) for content in file_contents],
            entities=all_entities,
            unavailable=unavailable,
        )
        llm_input = packed.llm_input
        user_turn_metadata = packed.enrichment_data
    return llm_input, user_turn_metadata


async def _use_vision_model_for_images(
    request: BaseAgentRequest,
    file_contents: list[dict[str, Any]],
    history: list[dict[str, Any]],
    current_user: AuthenticatedPrincipal,
) -> None:
    """Point ``request.model`` at a model that accepts images when the turn or its replayed history carries images.

    The resolution is deterministic (the requested model when it can view images, else the tenant's vision model),
    so every turn while an image stays in history runs on the same model and keeps its cached prompt prefix.
    """
    if any(is_ready_vision_file(content) for content in file_contents) or count_attachment_images(history):
        request.model = await resolve_vision_model(current_user.tenant_name, request.model)


def _conversation_history_for_query_rewrite(
    history: list[dict[str, Any]] | None,
) -> list[ConversationHistoryMessage]:
    """Use already-authorized rebuilt history as query-rewrite context."""
    rewrite_history: list[ConversationHistoryMessage] = []
    for message in history or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = message.get("content")
        # An image turn's content is its text parts plus image references; the rewrite reads the text.
        text = extract_text_from_content(content) if isinstance(content, str | list) else ""
        if text.strip():
            rewrite_history.append({"role": role, "content": text})
    return rewrite_history[-ConversationService.REWRITE_HISTORY_TURNS :]


# Memory-write suppression fallback: origin types whose kickoff turn carries no
# human-typed message, used only when ``request.automated`` is unset. This is a
# separate axis from titling — titling keys off conversation visibility (see
# ``USER_VISIBLE_CHAT_ORIGIN_TYPES``), so ``workflow_chat`` appears in both sets
# for different reasons: it is user-visible (gets a title) yet its autonomous
# kickoff turn is machine-authored (no memory write by default).
_MEMORY_SUPPRESSED_BY_DEFAULT_ORIGIN_TYPES = NON_INTERACTIVE_ORIGIN_TYPES | {
    WORKFLOW_CHAT_ORIGIN_TYPE,
    EXPERIMENT_ORIGIN_TYPE,
}


def _should_auto_title(origin_type: str | None) -> bool:
    """Whether a conversation of this origin is surfaced in the chat UI.

    User-visible conversations need a human-readable title so they are
    findable; headless origins (system jobs, raw API surfaces) do not.
    """
    return origin_type in USER_VISIBLE_CHAT_ORIGIN_TYPES


def _resolve_automated_turn(automated: bool | None, origin_type: str | None) -> bool:
    """Whether THIS turn was machine-initiated (no human author).

    Honors the explicit per-turn ``request.automated`` flag. When unset, falls
    back to the conservative origin-based inference so today's behavior — no
    memory writes for workflow/system kickoffs — is preserved until callers
    send the flag.
    """
    if automated is not None:
        return automated
    return origin_type in _MEMORY_SUPPRESSED_BY_DEFAULT_ORIGIN_TYPES


def _conversation_has_agent_active_goal(conversation: ConversationData) -> bool:
    metadata = getattr(conversation, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    goal_id = metadata.get(GOAL_METADATA_ACTIVE_ID_KEY)
    status = metadata.get(GOAL_METADATA_ACTIVE_STATUS_KEY)
    return isinstance(goal_id, str) and bool(goal_id) and isinstance(status, str) and status in GOAL_ACTIVE_STATUSES


async def _enter_goal_mode_for_turn(
    request_context: RuntimeContext,
    *,
    conversation_id: str,
) -> GoalSnapshot | None:
    """Turn on goal mode for this turn when the conversation has an active goal.

    The only block built here is the static goal-mode guidance, which renders in
    the session region of the system prefix and is byte-identical on every
    request while the goal is active. Durable state reaches the model entirely
    through the conversation's persisted ``<goal_transition>`` events, so this
    also reconciles those events against the goal before the turn is assembled,
    repairing a transition whose best-effort write was lost.
    """
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        return None
    assert snapshot.goal is not None

    await GoalService.reconcile_goal_state_event(snapshot)
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    return snapshot


async def refresh_goal_mode_for_turn(
    request_context: RuntimeContext,
    *,
    conversation_id: str,
) -> GoalSnapshot | None:
    """Re-resolve goal mode after acquiring the conversation serializer.

    The goal can start or end between the first read and the serializer, so
    goal mode is torn down and re-entered rather than patched.
    """
    _exit_goal_mode(request_context)
    return await _enter_goal_mode_for_turn(
        request_context,
        conversation_id=conversation_id,
    )


def _exit_goal_mode(request_context: RuntimeContext) -> None:
    request_context.replace_runtime_prompt_blocks(
        {
            name: content
            for name, content in request_context.runtime_prompt_blocks.items()
            if name != GOAL_MODE_PROMPT_BLOCK_NAME
        }
    )
    request_context.goal_mode_active = False


class PreparedActiveGoal(NamedTuple):
    snapshot: GoalSnapshot | None
    duration_ms: float | None


async def prepare_active_goal(
    conversation: ConversationData,
    *,
    conversation_id: str,
    surface: str,
) -> PreparedActiveGoal:
    """Prepare the goal snapshot that controls tool visibility."""
    if not _conversation_has_agent_active_goal(conversation):
        return PreparedActiveGoal(snapshot=None, duration_ms=None)
    started_at = time.perf_counter()
    snapshot = await GoalService.get_active_goal(conversation_id)
    duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
    _emit_preparation_timing("active_goal", duration_ms, surface=surface)
    return PreparedActiveGoal(snapshot=snapshot, duration_ms=duration_ms)


class ChatRunPreparation(NamedTuple):
    agent_input: Any
    capability_query: str
    request_context: RuntimeContext
    conversation_history: Any
    should_auto_title: bool
    schedule_memory: bool
    initial_seq: int
    seq_block_end: int
    # The persisted user message this run answers. A fresh turn's message sits
    # just before ``initial_seq``; a failed-turn retry reuses an earlier one.
    user_seq: int
    user_turn_started_at: datetime | None = None
    regenerated_root_agent_event: ConversationPartData | None = None


class AdmittedChatInput(NamedTuple):
    """Human input committed before its turn waits for root-turn ownership."""

    conversation_id: str
    message_id: str
    root_call_id: str
    content: str
    initial_seq: int
    seq_block_end: int
    user_seq: int
    started_at: datetime | None
    file_contents: list[dict[str, Any]]
    retrieval_mode: RetrievalMode


async def admit_agent_chat_input(
    *,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    agent: Any,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    eval_environment: str | None = None,
    accepted_started_at: datetime | None = None,
    authorized_file_contents: list[JsonObject] | None = None,
) -> AdmittedChatInput:
    """Commit human input before its response can wait or be interrupted.

    Preparation later enriches the same row under root-turn ownership.
    """
    retrieval_mode = resolve_retrieval_mode(agent.config.retrieval_mode, request.retrieval_mode)
    file_contents = (
        authorized_file_contents
        if authorized_file_contents is not None
        else await gather_authorized_attachment_contents(request.attachment_ids, current_user)
    )
    if request.attachment_ids and not file_contents:
        raise ApiError(400, ErrorCode.CHAT_ATTACHMENTS_INVALID, "No valid attachments found")
    # Admission persists the turn before history is rebuilt; preparation resolves again with the history.
    await _use_vision_model_for_images(request, file_contents, [], current_user)
    replay_text, user_turn_metadata = _prepare_enriched_llm_input(
        request,
        message=request.message,
        kb_results=None,
        kb_chunk_limit=None,
        file_contents=file_contents,
        all_entities=[],
        unavailable=[],
    )
    initial_seq, started_at = await reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        message_id=message_id,
        content=request.message,
        log_label="admitted chat",
        root_call_id=root_call_id,
        user_turn_metadata=user_turn_metadata,
        extra_metadata={"retrieval_mode": retrieval_mode},
        turn_input=build_turn_input_artifact(
            build_user_content(
                enriched_text=replay_text,
                file_contents=file_contents,
                image_detail=request.image_detail,
            )
        ),
        attachment_ids=request.attachment_ids,
        eval_environment=eval_environment,
        accepted_started_at=accepted_started_at,
    )
    return AdmittedChatInput(
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=root_call_id,
        content=request.message,
        initial_seq=initial_seq,
        seq_block_end=initial_seq - 1 + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
        user_seq=initial_seq - 1,
        started_at=started_at,
        file_contents=file_contents,
        retrieval_mode=retrieval_mode,
    )


async def admit_failed_chat_turn_retry(
    *,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    agent: Any,
    agent_db_id: str,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    origin_type: str,
    accepted_request: JsonObject,
    run_id: str,
    on_accepted: Callable[[str], Awaitable[None]],
) -> tuple[AdmittedChatInput, str]:
    """Admit a retry of the caller's latest failed turn: its persisted message, a new run.

    Returns the admitted input (the original user message, fresh sequence space
    after everything the failed attempt wrote) and the new run id. Attachments
    are re-authorized for the retrying caller.
    """
    admission = await admit_failed_turn_retry(
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=root_call_id,
        user_id=current_user.user_id,
        agent_id=agent_db_id,
        stream=request.stream,
        origin_type=origin_type,
        client_call_id=request.call_id,
        accepted_request=accepted_request,
        run_id=run_id,
    )
    await on_accepted(admission.run_id)

    async with conversation_run_freshness(admission.run_id):
        retrieval_mode = resolve_retrieval_mode(agent.config.retrieval_mode, request.retrieval_mode)
        file_contents = await gather_authorized_attachment_contents(request.attachment_ids, current_user)
        if request.attachment_ids and not file_contents:
            raise ApiError(400, ErrorCode.CHAT_ATTACHMENTS_INVALID, "No valid attachments found")
        if admission.user_seq is None:
            admitted = await admit_agent_chat_input(
                request=request,
                current_user=current_user,
                agent=agent,
                conversation_id=conversation_id,
                message_id=message_id,
                root_call_id=root_call_id,
                accepted_started_at=admission.user_started_at,
                authorized_file_contents=file_contents,
            )
            return admitted, admission.run_id
        assert admission.initial_seq is not None  # Existing input owns the retry's newly reserved response range.
        admitted = AdmittedChatInput(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            content=request.message,
            initial_seq=admission.initial_seq,
            seq_block_end=admission.initial_seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
            user_seq=admission.user_seq,
            started_at=admission.user_started_at,
            file_contents=file_contents,
            retrieval_mode=retrieval_mode,
        )
        return admitted, admission.run_id


async def validate_regenerate_target(
    target_part_id: str,
    *,
    conversation_id: str,
    is_new_conversation: bool,
) -> ConversationPartData:
    if is_new_conversation:
        raise ApiError(
            404,
            ErrorCode.CONVERSATION_PART_NOT_FOUND,
            "Cannot regenerate in a new conversation: the target user message does not exist.",
        )
    target_part = await ConversationService.get_conversation_part(target_part_id)
    if target_part is None or target_part.conversation_id != conversation_id:
        raise ApiError(
            404, ErrorCode.CONVERSATION_PART_NOT_FOUND, f"Regenerate target part not found: {target_part_id}"
        )
    if target_part.part_type != "user":
        raise ApiError(400, ErrorCode.REGENERATION_TARGET_INVALID, "Regenerate target must be a user message.")
    if target_part.replaced_at is not None:
        raise ApiError(409, ErrorCode.CONVERSATION_MESSAGE_REPLACED, "Regenerate target has already been replaced.")
    return target_part


async def _rebuild_chat_history_for_request(
    *,
    request: BaseAgentRequest,
    agent: Any,
    conversation: ConversationData,
    conversation_id: str,
    is_new_conversation: bool,
    current_user: AuthenticatedPrincipal,
    admitted_input: AdmittedChatInput | None = None,
) -> tuple[Any, str, bool, ConversationPartData | None]:
    """Rebuild history and handle regenerate-replaced-at cascades.

    Each returned message carries its source part seq under ``_seq``.

    The history-window flag reports whether a memory checkpoint made this a *window*
    of the conversation rather than its full history. Only this function knows
    it — ``root_history_checkpoint`` hands it the window right here — so it
    is returned rather than inferred later from the shape of the messages. The
    final value carries a selector notice removed by the regeneration cascade.
    """
    checkpoint_invalidated = False
    regenerated_root_agent_event = None
    conversation_metadata = getattr(conversation, "metadata", None)
    if not isinstance(conversation_metadata, dict):
        conversation_metadata = {}
    regenerate_after_user_part_id = request.regenerate_after_user_part_id
    if regenerate_after_user_part_id:
        target_part = await validate_regenerate_target(
            regenerate_after_user_part_id,
            conversation_id=conversation_id,
            is_new_conversation=is_new_conversation,
        )

        # Admitted chat input settled the superseded turn before it took root-turn
        # ownership. Other callers flip the cancel token on any in-flight run here,
        # BEFORE the cascade, so the prior turn stops streaming into replaced rows.
        if admitted_input is None:
            cancelled_root_call_ids = await cancel_active_runs_for_conversation(
                conversation_id,
                tenant=current_user.tenant_name,
                user_id=current_user.user_id,
                require_settled=True,
            )
            if cancelled_root_call_ids:
                logger.info(
                    "Regenerate cancelled in-flight runs before cascade",
                    data={
                        "conversation_id": conversation_id,
                        "cancelled_root_call_ids": cancelled_root_call_ids,
                    },
                )

        regenerated_root_agent_event = await load_regenerated_root_agent_event_best_effort(
            source_user=target_part, target_agent_id=agent._db_agent_id
        )
        try:
            replaced_count, checkpoint_invalidated = await root_turn.truncate_from_user_part(
                conversation_id=conversation_id,
                part_id=target_part.id,
                preserve_part_id=admitted_input.message_id if admitted_input is not None else None,
            )
        except ConversationTruncationBlocked as exc:
            raise ApiError(409, ErrorCode.CONVERSATION_TRUNCATION_BLOCKED, str(exc)) from exc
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
            if admitted_input is not None:
                # The losing regenerate's admitted message must not linger under the superseded ancestor.
                await ConversationService.mark_conversation_part_replaced(conversation_id, admitted_input.message_id)
            raise ApiError(
                409,
                ErrorCode.CONVERSATION_MESSAGE_REPLACED,
                "Regenerate target was concurrently replaced by another request; reload the conversation and retry.",
            )

    conversation_origin_type = conversation.origin_type

    if not is_new_conversation:
        checkpoint = None if checkpoint_invalidated else root_history_checkpoint(conversation)
        history = await rebuild_root_history(
            conversation_id,
            conversation=None if checkpoint_invalidated else conversation,
            checkpoint=checkpoint,
        )
        return (
            history,
            conversation_origin_type,
            checkpoint is not None,
            regenerated_root_agent_event,
        )

    return [], conversation_origin_type, False, regenerated_root_agent_event


async def _build_conversation_recall_body(
    *,
    memory_policy: MemoryPolicy,
    user_id: str,
    agent_id: str,
    query: str,
    exclude_conversation_id: str | None,
    gather_label: str,
) -> tuple[str | None, list[ContextLoadingWarning]]:
    recall = await auto_recall_conversations(
        memory_policy=memory_policy,
        user_id=user_id,
        agent_id=agent_id,
        query=query,
        exclude_conversation_id=exclude_conversation_id,
        timeout_sec=_GATHER_TIMEOUT_CONVERSATION_RECALL,
        label=f"{gather_label} conversation_recall",
    )
    body = await format_conversation_recall_best_effort(
        list(recall.matches),
        max_total_chars=memory_policy.conversation_max_chars,
        max_matches=memory_policy.conversation_limit,
        timeout_sec=_GATHER_TIMEOUT_CONVERSATION_RECALL,
        label=f"{gather_label} format_conversation_recall",
    )
    return body, auto_recall_warnings("Past conversations", recall)


async def prepare_agent_chat_run(
    *,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    agent: Any,
    request_agent_id: str,
    agent_db_id: str,
    user_settings: JsonObject,
    allowed_kb_ids: Any,
    conversation: ConversationData,
    conversation_id: str,
    prepared_active_goal: PreparedActiveGoal | None,
    message_id: str,
    is_new_conversation: bool,
    origin_type: str,
    origin_metadata: JsonObject | None = None,
    root_call_id: str | None = None,
    preparation_progress_callback: Callable[[str, str], Coroutine[Any, Any, None]] | None = None,
    gather_label: str = "chat",
    kb_failure_label: str = "Knowledge base search",
    context_refs_failure_label: str = "Context reference resolution",
    log_label: str = "agent",
    preflight_started_at: float | None = None,
    preflight_timings_ms: Mapping[str, float] | None = None,
    eval_environment: str | None = None,
    eval_tool_mocks: list[JsonObject] | None = None,
    eval_tool_effects_mode: Literal["live", "isolated"] | None = None,
    isolated_evaluation: bool = False,
    admitted_input: AdmittedChatInput | None = None,
) -> ChatRunPreparation:
    """Gather turn context, build agent input, and persist the user message.

    With ``admitted_input`` the user message is already committed: preparation
    enriches that row instead of inserting one.
    """
    return await _ChatPreparation(
        request=request,
        current_user=current_user,
        agent=agent,
        request_agent_id=request_agent_id,
        agent_db_id=agent_db_id,
        user_settings=user_settings,
        allowed_kb_ids=allowed_kb_ids,
        conversation=conversation,
        conversation_id=conversation_id,
        prepared_active_goal=prepared_active_goal,
        message_id=message_id,
        is_new_conversation=is_new_conversation,
        origin_type=origin_type,
        root_call_id=root_call_id,
        preparation_progress_callback=preparation_progress_callback,
        gather_label=gather_label,
        kb_failure_label=kb_failure_label,
        context_refs_failure_label=context_refs_failure_label,
        log_label=log_label,
        preflight_started_at=preflight_started_at,
        preflight_timings_ms=preflight_timings_ms,
        eval_environment=eval_environment,
        eval_tool_mocks=eval_tool_mocks,
        eval_tool_effects_mode=eval_tool_effects_mode,
        isolated_evaluation=isolated_evaluation,
        admitted_input=admitted_input,
    ).execute()


@dataclass(eq=False, repr=False)
class _ChatPreparation:
    """Coordinate the dependent reads, prompt assembly and persistence for one chat turn."""

    request: BaseAgentRequest
    current_user: AuthenticatedPrincipal
    agent: Any
    request_agent_id: str
    agent_db_id: str
    user_settings: JsonObject
    allowed_kb_ids: Any
    conversation: ConversationData
    conversation_id: str
    prepared_active_goal: PreparedActiveGoal | None
    message_id: str
    is_new_conversation: bool
    origin_type: str
    root_call_id: str | None
    preparation_progress_callback: Callable[[str, str], Coroutine[Any, Any, None]] | None
    gather_label: str
    kb_failure_label: str
    context_refs_failure_label: str
    log_label: str
    preflight_started_at: float | None
    preflight_timings_ms: Mapping[str, float] | None
    eval_environment: str | None
    eval_tool_mocks: list[JsonObject] | None
    eval_tool_effects_mode: Literal["live", "isolated"] | None
    isolated_evaluation: bool
    admitted_input: AdmittedChatInput | None

    async def execute(self) -> ChatRunPreparation:
        await self._bind_request()
        self.progress.record("resolve_user_timezone", self.timezone_resolution_started_at)
        self.progress.record_preflight()

        self._start_turn_reads()
        self._start_history_and_attachments()
        self._start_context_search()
        self._start_recall()
        self._start_prompt_reads()

        await self._gather_context()
        await self._build_input()
        self._build_request_context()
        await self._apply_prompt_blocks()
        return await self._persist_turn()

    async def _bind_request(self) -> None:
        if self.admitted_input is not None and (
            self.admitted_input.conversation_id != self.conversation_id
            or self.admitted_input.message_id != self.message_id
            or self.admitted_input.root_call_id != self.root_call_id
            or self.admitted_input.content != self.request.message
        ):
            raise ValueError("Admitted chat input does not match its preparation")
        if self.request.retry_failed_turn and self.admitted_input is None:
            raise ValueError("A failed-turn retry is prepared only from its admitted input")

        self.retrieval_options = resolve_agent_retrieval_options(
            self.agent.config.kb_retrieval_options,
            self.request.retrieval_options,
            explicit_query_rewrite=(
                self.request.enable_query_rewrite if "enable_query_rewrite" in self.request.model_fields_set else None
            ),
        )
        self.request.retrieval_options = self.retrieval_options

        self.preparation_start = time.perf_counter()
        self.progress = PreparationProgress(
            self.gather_label, self.preparation_progress_callback, self.preflight_started_at, self.preflight_timings_ms
        )
        self.is_evaluation = self.eval_environment is not None or self.origin_type == EXPERIMENT_ORIGIN_TYPE
        # An evaluated candidate's system blocks render as the saved agent would; other blocks stay request additions.
        evaluated_blocks = await prompt_block_payloads_for_principal(
            self.request.prompt_blocks if self.is_evaluation else None, current_principal=self.current_user
        )
        self.composed_blocks = [block for block in evaluated_blocks if block.message == "system"]
        self.timezone_resolution_started_at = time.perf_counter()
        self.settings_service = await get_settings_service()
        self.user_timezone = (
            eval_environment_timezone(self.eval_environment)
            if self.is_evaluation
            else await self.settings_service.resolve_user_timezone(
                self.current_user.user_id,
                client_timezone=self.request.client_timezone,
                user_settings=self.user_settings,
            )
        )
        self.model_message = self.request.message
        self.conversation_metadata = (
            self.conversation.metadata if isinstance(getattr(self.conversation, "metadata", None), dict) else {}
        )
        set_conversation_id(self.conversation_id)
        set_conversation_metadata(self.conversation_metadata)
        ensure_request_cache()

    def _start_turn_reads(self) -> None:
        self.retrieval_mode: RetrievalMode = (
            self.admitted_input.retrieval_mode
            if self.admitted_input is not None
            else resolve_retrieval_mode(self.agent.config.retrieval_mode, self.request.retrieval_mode)
        )
        self.request.retrieval_mode = self.retrieval_mode
        if self.retrieval_mode == "tool_calls" and self.allowed_kb_ids:
            try:
                validate_retrieval_tool_access(
                    self.retrieval_mode,
                    self.allowed_kb_ids,
                    self.agent.resolve_selected_tool_names(
                        self.request.selected_tools,
                        request_context=RuntimeContext(
                            retrieval_mode=self.retrieval_mode,
                            eval_environment=self.eval_environment,
                            memory_enabled=self.user_settings["capabilities"]["memoryEnabled"],
                            chat_search_enabled=self.user_settings["capabilities"]["chatSearchEnabled"],
                        ),
                    ),
                )
            except ValueError as exc:
                raise ApiError(400, ErrorCode.TOOL_SELECTION_INVALID, str(exc)) from exc
        self.defer_kb_search_until_history = bool(self.allowed_kb_ids and self.retrieval_options.enable_query_rewrite)

        async def _reserve_input_seq() -> int:
            if self.admitted_input is not None:
                return self.admitted_input.initial_seq
            return await conversation_part_store.reserve_conversation_part_seq_block(self.conversation_id)

        self.seq_reservation_task = self.progress.create_task("seq_reservation", _reserve_input_seq())

        preflight_active_goal = self.prepared_active_goal

        async def _resolve_active_goal() -> PreparedActiveGoal:
            """The goal read takes only ``conversation`` and ``conversation_id``.

            Both are already in hand, so this depends on nothing the gather
            produces and belongs inside it rather than after it. A caller that
            already resolved the goal during preflight short-circuits with no I/O.
            """
            if preflight_active_goal is not None:
                return preflight_active_goal
            return await prepare_active_goal(
                self.conversation,
                conversation_id=self.conversation_id,
                surface=self.gather_label,
            )

        # Emits its own timing, so it is not wrapped in ``create_preparation_task``;
        # like the recall tasks its result is read back from the handle.
        self.active_goal_task = asyncio.create_task(_resolve_active_goal(), name=f"{self.gather_label}_active_goal")

    def _start_history_and_attachments(self) -> None:
        async def _auto_skip_pending_questions() -> None:
            """Resolve stale pending-question markers ahead of the history rebuild.

            History is the only prep step that reads pending-question state, so the
            skip is chained directly in front of the rebuild. KB search, recall,
            user-profile, and prompt-block loading do not read that state and run
            concurrently with this skip.
            """
            if self.is_new_conversation or self.request.regenerate_after_user_part_id:
                return
            step_start = time.perf_counter()
            await _with_timeout(
                agent_chat_runtime.auto_skip_pending_question_requests(
                    conversation_id=self.conversation_id,
                    user_id=self.current_user.user_id,
                ),
                _GATHER_TIMEOUT_AUTO_SKIP_PENDING_QUESTIONS,
                None,
                self.progress.timeout_label("auto_skip_pending_questions"),
            )
            self.progress.record("auto_skip_pending_questions", step_start)

        async def _rebuild_history_after_auto_skip():
            await _auto_skip_pending_questions()
            history, *rest = await self.progress.timed_step(
                "history",
                _rebuild_chat_history_for_request(
                    request=self.request,
                    agent=self.agent,
                    conversation=self.conversation,
                    conversation_id=self.conversation_id,
                    is_new_conversation=self.is_new_conversation,
                    current_user=self.current_user,
                    admitted_input=self.admitted_input,
                ),
            )
            if self.admitted_input is not None and not self.request.retry_failed_turn:
                # The run supplies the admitted message as its input; history must not repeat it.
                history = without_input_seq(history, self.admitted_input.user_seq)
            return (history, *rest)

        self.history_task = asyncio.create_task(_rebuild_history_after_auto_skip(), name=f"{self.gather_label}_history")

        async def _load_file_contents() -> list[dict[str, Any]]:
            if self.admitted_input is not None:
                return self.admitted_input.file_contents
            return await gather_authorized_attachment_contents(self.request.attachment_ids, self.current_user)

        self.file_contents_task = self.progress.create_task("attachments", _load_file_contents())

    def _start_context_search(self) -> None:
        async def _image_contents_for_kb_search() -> list[dict[str, Any]] | None:
            """Image attachments for caption-first KB search.

            Only blocks on the attachment fetch when the turn actually carries
            attachments, so text-only turns keep their original timing and never
            couple KB search to attachment loading.
            """
            if not self.request.attachment_ids:
                return None
            return await asyncio.shield(self.file_contents_task)

        def _kb_search_timeout_outcome() -> KnowledgeSearchOutcome:
            # A KB-search timeout degrades retrieval just like a failure. Warn
            # whenever there were KBs to search, regardless of how they were
            # selected, so the model never confidently answers without retrieval.
            return KnowledgeSearchOutcome(
                None,
                [
                    _context_loading_timeout_warning(
                        "knowledge_bases",
                        requested_count=len(self.allowed_kb_ids),
                    )
                ]
                if self.allowed_kb_ids
                else [],
            )

        async def _kb_search_with_timeout(conversation_history_for_rewrite: list[ConversationHistoryMessage] | None):
            # Caption image attachments into the search text before embedding so a
            # multimodal turn searches over its images, not just request.message.
            image_contents = await _image_contents_for_kb_search()
            return await _with_timeout(
                search_knowledge_bases_best_effort(
                    self.allowed_kb_ids,
                    message=self.model_message,
                    model=self.request.model,
                    retrieval_options=self.retrieval_options,
                    conversation_history_for_rewrite=conversation_history_for_rewrite,
                    image_contents=image_contents,
                    failure_label=self.kb_failure_label,
                ),
                GATHER_TIMEOUT_KB_SEARCH,
                _kb_search_timeout_outcome(),
                self.progress.timeout_label("kb_search"),
            )

        async def _search_kb_with_authorized_history():
            """Start KB search as soon as access-checked history is available."""
            self.conversation_history, *_ = await asyncio.shield(self.history_task)
            return await _kb_search_with_timeout(_conversation_history_for_query_rewrite(self.conversation_history))

        kb_search_awaitable = (
            (
                _search_kb_with_authorized_history()
                if self.defer_kb_search_until_history
                else _kb_search_with_timeout(None)
            )
            if self.retrieval_mode != "tool_calls"
            else None
        )
        self.context_refs_task = self.progress.create_task(
            "context_refs",
            _with_timeout(
                _resolve_context_refs(
                    self.request.context_refs,
                    failure_label=self.context_refs_failure_label,
                ),
                _GATHER_TIMEOUT_CONTEXT_REFS,
                ContextResolutionOutcome(
                    [],
                    _all_context_refs_unavailable(self.request.context_refs, "timeout"),
                    [
                        _context_loading_timeout_warning(
                            "context_refs",
                            requested_count=len(self.request.context_refs)
                            if isinstance(self.request.context_refs, list)
                            else None,
                        )
                    ]
                    if self.request.context_refs
                    else [],
                ),
                self.progress.timeout_label("context_refs"),
            ),
        )
        self.kb_search_task = (
            self.progress.create_task("kb_search", kb_search_awaitable) if kb_search_awaitable is not None else None
        )

    def _start_recall(self) -> None:
        # Auto-recall is opt-in: when the matching flag of the run's resolved policy
        # is off, the recall coroutine is never created.
        memory_policy = self.request.memory_policy
        if memory_policy is None:
            raise ValueError("Chat preparation requires the request's resolved memory policy")
        self.memory_policy = memory_policy
        self.archival_recall_task = (
            self.progress.create_task(
                "archival_recall",
                auto_recall_archival_memory(
                    memory_policy=self.memory_policy,
                    user_id=self.current_user.user_id,
                    message=self.model_message,
                    agent_id=self.agent_db_id,
                    timeout_sec=_GATHER_TIMEOUT_ARCHIVAL_RECALL,
                    label=f"{self.gather_label} archival_recall",
                ),
            )
            if self.memory_policy.archival_auto_recall
            else None
        )
        self.conversation_recall_task = (
            self.progress.create_task(
                "conversation_recall",
                _build_conversation_recall_body(
                    memory_policy=self.memory_policy,
                    user_id=self.current_user.user_id,
                    agent_id=self.agent_db_id,
                    query=self.model_message,
                    exclude_conversation_id=self.conversation_id,
                    gather_label=self.gather_label,
                ),
            )
            if self.memory_policy.conversation_auto_recall
            else None
        )
        self.user_profile_task = (
            self.progress.create_task(
                "user_profile",
                _with_timeout(
                    fetch_user_profile(),
                    _GATHER_TIMEOUT_USER_PROFILE,
                    None,
                    self.progress.timeout_label("user_profile"),
                ),
            )
            if not self.is_evaluation
            else None
        )
        self.pre_llm_tasks = [
            self.history_task,
            self.file_contents_task,
            self.context_refs_task,
            *([self.kb_search_task] if self.kb_search_task is not None else []),
        ]
        # Gathered for cancel-drain safety, but their results are read back from the
        # task handles (below) rather than positionally — a skipped recall is absent
        # from this list, not a ``None`` placeholder.
        self.handle_read_tasks = [
            *(
                task
                for task in (self.archival_recall_task, self.conversation_recall_task, self.user_profile_task)
                if task is not None
            ),
            self.active_goal_task,
        ]

    def _start_prompt_reads(self) -> None:
        all_db_prompt_blocks_task = self.progress.create_task(
            "prompt_block_rows",
            _with_required_timeout(
                load_db_prompt_blocks(None, include_unavailable=True, include_all_dynamic_overrides=False),
                GATHER_TIMEOUT_CONTEXT_BLOCKS,
                self.progress.timeout_label("prompt_block_rows"),
            ),
        )
        prompt_configs_task = self.progress.create_task(
            "prompt_configs",
            load_turn_prompt_configs(
                None if self.is_evaluation else self.current_user.user_id,
                self.agent,
                self.request.prompt_block_removals,
            ),
        )

        self.prompt_state_task = self.progress.create_task(
            "prompt_state",
            compose_candidate_blocks(self.agent, prompt_configs_task, all_db_prompt_blocks_task, self.composed_blocks),
        )
        self.authoring_block = settings_authoring_block(self.conversation)
        # Older Settings clients supply the same named block with client-version-specific instructions.
        self.request_blocks = [
            block
            for block in self.request.prompt_blocks or []
            if self.authoring_block is None or block.name != self.authoring_block.name
        ]
        system_blocks = [block for block in self.request_blocks if block.message == "system"]
        if self.authoring_block is not None:
            system_blocks.append(self.authoring_block)

        async def _load_stored_system_prompt() -> tuple[str, StoredSystemPrompt | None, str, str]:
            """The root scope's request digest and stored prompt; the digest needs this turn's goal state."""
            goal_mode_active = (await self.active_goal_task).snapshot is not None
            request_scope = request_scope_digest(
                knowledge_bases=self.request.knowledge_bases,
                skills=self.request.skills,
                artifacts=self.request.artifacts,
                bound_tools=get_tools(),
                retrieval_mode=self.request.retrieval_mode,
                goal_mode_active=goal_mode_active,
                system_prompt_blocks=[block.model_dump(mode="json") for block in system_blocks],
            )
            withdrawal_revision = await core_memory_withdrawal_revision(
                user_id=self.current_user.user_id, agent_id=self.agent._db_agent_id, policy=self.memory_policy
            )
            # The saved configuration alone, so a bare wake finds this prompt; request_scope covers the composed blocks.
            loaded_configs, loaded_rows = await asyncio.gather(prompt_configs_task, all_db_prompt_blocks_task)
            configuration_digest = prompt_configuration_digest(
                self.agent,
                prompt_config=_prompt_config_for_agent(loaded_configs, self.agent),
                db_prompt_blocks=loaded_rows,
            )
            stored = await load_conversation_system_prompt(
                self.conversation_id,
                system_prompt_scope(
                    self.agent,
                    delegated=False,
                    user_id=self.current_user.user_id,
                    request_scope=request_scope,
                    memory_policy=self.memory_policy,
                    withdrawal_revision=withdrawal_revision,
                    configuration_digest=configuration_digest,
                ),
            )
            return request_scope, stored, withdrawal_revision, configuration_digest

        self.stored_system_prompt_task = self.progress.create_task("stored_system_prompt", _load_stored_system_prompt())

        async def _build_prompt_block_sources_after_dependencies() -> tuple[Any, list[PromptBlockDefinition]]:
            loaded_prompt_configs, loaded_db_prompt_blocks = await self.prompt_state_task
            # Goal mode adds the goal skill and its dependencies to the catalog blocks, and artifact-gated blocks
            # (available_skills, available_artifacts) read this run's resource composition; bind both here, in the
            # task that builds the blocks, from the same goal read the system-prompt scope uses.
            goal_mode_active = (await self.active_goal_task).snapshot is not None
            bind_goal_mode_active(goal_mode_active)
            catalog_context = RuntimeContext(
                skills=self.request.skills,
                artifacts=self.request.artifacts,
                goal_mode_active=goal_mode_active,
                memory_enabled=self.user_settings["capabilities"]["memoryEnabled"],
                chat_search_enabled=self.user_settings["capabilities"]["chatSearchEnabled"],
                retrieval_mode=self.retrieval_mode,
                eval_environment=self.eval_environment,
            )

            apply_lab_tool_behavior(catalog_context)
            if self.isolated_evaluation:
                catalog_context.tool_effects_mode = "isolated"
            await self.agent.bind_runtime_artifact_types(catalog_context)
            # Default-tool turns skip explicit-selection preflight. Bind their callable set
            # in the task that renders the snapshot, before the first system prompt is frozen.
            if get_tools() is None:
                set_tools(
                    self.agent.resolve_selected_tool_names(self.request.selected_tools, request_context=catalog_context)
                )
            return await _build_prompt_block_sources_for_agent(
                self.agent,
                prompt_configs=loaded_prompt_configs,
                preload_only=False,
                label=self.progress.timeout_label("prompt_blocks"),
                db_prompt_blocks=loaded_db_prompt_blocks,
                eval_environment=self.eval_environment,
                is_evaluation=self.is_evaluation,
                user_timezone=self.user_timezone,
                renders_system_prompt=(await self.stored_system_prompt_task)[1] is None,
            )

        self.prompt_blocks_task = self.progress.create_task(
            "prompt_blocks", _build_prompt_block_sources_after_dependencies()
        )

    async def _gather_context(self) -> None:
        fixed_tasks = [
            *self.pre_llm_tasks,
            self.prompt_state_task,
            self.prompt_blocks_task,
            self.seq_reservation_task,
        ]
        gathered = await _gather_or_cancel([*fixed_tasks, *self.handle_read_tasks, self.stored_system_prompt_task])
        (
            conv_history_result,
            self.file_contents,
            self.context_resolution,
            (self.prompt_configs, self.all_db_prompt_blocks),
            prompt_block_sources,
            _reserved_seq,
        ) = [result for task, result in zip(fixed_tasks, gathered, strict=False) if task is not self.kb_search_task]
        self.kb_search = (
            self.kb_search_task.result() if self.kb_search_task is not None else KnowledgeSearchOutcome(None, [])
        )
        self.user_profile = self.user_profile_task.result() if self.user_profile_task is not None else None
        self.archival_recall = self.archival_recall_task.result() if self.archival_recall_task is not None else None
        self.archival_recall_matches = list(self.archival_recall.matches) if self.archival_recall is not None else None
        self.conversation_recall_body, self.conversation_recall_warnings = (
            self.conversation_recall_task.result() if self.conversation_recall_task is not None else (None, [])
        )
        fire_and_forget(
            _warm_sub_agent_prompt_blocks(
                self.agent,
                self.all_db_prompt_blocks,
                eval_environment=self.eval_environment,
                is_evaluation=self.is_evaluation,
                user_timezone=self.user_timezone,
            ),  # type: ignore[arg-type]
            description="sub_agent_prompt_block_warm",
        )

        (
            self.conversation_history,
            self.conversation_origin_type,
            self.history_windowed,
            self.regenerated_root_agent_event,
        ) = conv_history_result  # type: ignore[misc]
        self.should_auto_title = _should_auto_title(self.conversation_origin_type)
        self.automated_turn = _resolve_automated_turn(self.request.automated, self.conversation_origin_type)
        self.schedule_memory = not self.automated_turn and not self.is_evaluation
        self.context_blocks_snapshot, self.db_prompt_blocks = prompt_block_sources  # type: ignore[misc]
        snapshot_metadata = _conversation_start_prompt_snapshot_metadata(
            conversation_metadata=self.conversation_metadata,
            context_blocks_snapshot=self.context_blocks_snapshot,
        )
        if snapshot_metadata:
            await _persist_conversation_start_prompt_snapshots(
                conversation_id=self.conversation_id,
                metadata=snapshot_metadata,
            )

    async def _build_input(self) -> None:
        all_entities = self.context_resolution.entities
        self.kb_results = self.kb_search.results
        # The root agent's registered-block snapshot is ``None`` only when the
        # build timed out or raised (a successful build always returns a dict,
        # possibly empty). Treat that — and a degraded prompt-config / db-block
        # load that feeds it — as silent system-prompt degradation worth warning
        # the model about, so it doesn't answer as if its full instructions loaded.
        context_loading_warnings = [
            *self.context_resolution.warnings,
            *self.kb_search.warnings,
            *auto_recall_warnings("Saved memories", self.archival_recall),
            *self.conversation_recall_warnings,
        ]
        if self.context_blocks_snapshot is None:
            context_loading_warnings.append(
                ContextLoadingWarning(
                    source="system_prompt",
                    code="prompt_blocks_degraded",
                    message="Part of the agent's configured system prompt could not be loaded for this turn.",
                )
            )
        if self.request.attachment_ids and not self.file_contents:
            raise ApiError(400, ErrorCode.CHAT_ATTACHMENTS_INVALID, "No valid attachments found")

        await _use_vision_model_for_images(
            self.request, self.file_contents, self.conversation_history or [], self.current_user
        )
        llm_input, self.user_turn_metadata = _prepare_enriched_llm_input(
            self.request,
            message=self.model_message,
            kb_results=self.kb_results,
            kb_chunk_limit=self.retrieval_options.context_chunk_limit,
            file_contents=self.file_contents,
            all_entities=all_entities,
            unavailable=self.context_resolution.unavailable,
        )

        if self.user_turn_metadata is None:
            self.user_turn_metadata = {}
        self.user_turn_metadata["automated"] = self.automated_turn
        self.user_turn_metadata["regenerated"] = self.request.regenerate_after_user_part_id is not None

        self.turn_prompt_reminders: list[str] = []
        self.user_turn_metadata = _add_memory_recall_to_turn(
            self.archival_recall_matches,
            self.conversation_recall_body,
            self.turn_prompt_reminders,
            self.user_turn_metadata,
            recall_owner_user_id=self.current_user.user_id,
        )
        context_warning_block = context_loading_warning_block(context_loading_warnings)
        if context_warning_block is not None:
            self.turn_prompt_reminders.append(context_warning_block)
            if self.user_turn_metadata is None:
                self.user_turn_metadata = {}
            self.user_turn_metadata["context_warnings"] = [warning.as_payload() for warning in context_loading_warnings]

        self.agent_input = build_user_content(
            enriched_text=llm_input,
            file_contents=self.file_contents,
            image_detail=self.request.image_detail,
        )

    def _build_request_context(self) -> None:
        step_start = time.perf_counter()
        # Remember this turn's client timezone so the user's headless runs, SDK
        # calls, and scheduled jobs — which send none — can resolve one.
        if not self.is_evaluation:
            self.settings_service.capture_client_timezone(
                self.current_user.user_id,
                client_timezone=self.request.client_timezone,
                user_settings=self.user_settings,
            )
        self.request_context = build_request_context(
            current_user=self.current_user,
            user_settings=self.user_settings,
            user_timezone=self.user_timezone,
            user_profile=self.user_profile,
            prompt_configs=self.prompt_configs,
            session_context=self.request.session_context,
        )
        self.progress.record("build_request_context", step_start)
        if self.is_evaluation:
            self.request_context.user_name = eval_actor_name()
            self.request_context.user_email = eval_actor_email()
            self.request_context.user_company = None
        # Automatic recall resolves this agent's assignments for enrichment only.
        # Keep the run's explicit/signed ceiling separate so children use their own
        # assignments when the caller omitted a KB selection.
        self.request_context.knowledge_bases = (
            list(self.request.knowledge_bases) if self.request.knowledge_bases is not None else None
        )
        self.request_context.knowledge_base_scope = get_knowledge_base_scope()
        self.request_context.retrieval_mode = self.retrieval_mode

        self.request_context.slide_context = build_automatic_slide_context(
            self.request.message, self.file_contents, self.kb_results
        )
        self.request_context.skills = list(self.request.skills) if self.request.skills is not None else None
        self.request_context.artifacts = list(self.request.artifacts) if self.request.artifacts is not None else None
        self.request_context.automated = self.automated_turn
        self.request_context.interactive_client = resolve_interactive_client(
            principal_kind=self.current_user.principal_kind,
            automated=self.automated_turn,
            origin_type=self.conversation_origin_type,
            requested_interactive=False if self.request._non_interactive_client else None,
        )
        self.request_context.origin_type = self.conversation_origin_type
        surface = (self.conversation.origin_metadata or {}).get("surface")
        self.request_context.origin_surface = surface if isinstance(surface, str) else None
        self.request_context.history_windowed = self.history_windowed
        self.request_context.eval_environment = self.eval_environment
        self.request_context.eval_tool_mocks = [] if self.eval_tool_mocks is None else self.eval_tool_mocks
        if self.eval_tool_effects_mode is not None:
            self.request_context.tool_effects_mode = self.eval_tool_effects_mode

        apply_lab_tool_behavior(self.request_context)
        if self.isolated_evaluation:
            self.request_context.tool_effects_mode = "isolated"
            self.request_context.automated = True
            self.request_context.interactive_client = False
        if self.user_timezone and (
            local_date := render_local_date_context(self.user_timezone, eval_environment=self.eval_environment)
        ):
            self.request_context.add_runtime_prompt_block("local_date", local_date)
        if self.eval_environment is not None:
            reminder = eval_environment_guidance(self.eval_environment)
            if reminder is not None:
                self.request_context.add_user_prompt_blocks(reminders=[reminder])
        response_preference_overrides = {
            field: value
            for field in ("voice", "style", "verbosity")
            if (value := getattr(self.request, field, None)) is not None
        }
        if response_preference_overrides:
            self.request_context.set_agent_response_preferences(response_preference_overrides)
            if override_block := response_preferences_override_block(
                voice=self.agent.config.voice,
                style=self.agent.config.style,
                verbosity=self.agent.config.verbosity,
                overrides=self.request_context.agent_response_preferences,
            ):
                self.request_context.add_runtime_prompt_block("response_preferences_override", override_block)
        self.request_context.set_memory_policy(self.memory_policy)
        if self.archival_recall_matches:
            self.request_context.set_archival_recall_items(build_archival_recall_items(self.archival_recall_matches))

    async def _apply_prompt_blocks(self) -> None:
        # The root agent's registered-block overrides must use the already-scoped
        # rows from its prompt-block build. Using all tenant rows lets a same-named
        # block owned by another agent replace this agent's saved body.
        raw_prompt_block_overrides = registered_prompt_block_overrides(self.db_prompt_blocks)
        if self.is_evaluation:
            raw_prompt_block_overrides = prompt_block_registry.evaluation_enabled(raw_prompt_block_overrides)
        prompt_block_overrides = render_prompt_block_templates(
            raw_prompt_block_overrides,
            agent_name=self.agent.name,
            request_context=self.request_context,
        )
        if isinstance(self.context_blocks_snapshot, dict):
            for block_name, override in prompt_block_overrides.items():
                if override.type == "dynamic" and override.body is not None:
                    self.context_blocks_snapshot[block_name] = override.body
            if self.is_evaluation:
                self.context_blocks_snapshot = prompt_block_registry.evaluation_enabled(self.context_blocks_snapshot)
        if raw_prompt_block_overrides:
            # The context carries RAW template bodies: each consuming agent
            # (this root agent here, sub-agents in ``prepare_request_context``)
            # renders them exactly once with its own name and values.
            self.request_context.set_prompt_block_overrides(raw_prompt_block_overrides)
        prompt_config_for_agent = _prompt_config_for_agent(self.prompt_configs, self.agent)
        prompt_block_payloads: list[PromptBlockDefinition | InlinePromptBlock] = [
            *render_runtime_prompt_block_bodies(
                runtime_db_prompt_blocks(self.db_prompt_blocks, prompt_config=prompt_config_for_agent),
                rendered_overrides=prompt_block_overrides,
                agent_name=self.agent.name,
                request_context=self.request_context,
            ),
            *await prompt_block_payloads_for_principal(
                [block for block in self.request_blocks if block not in self.composed_blocks],
                current_principal=self.current_user,
            ),
        ]
        if self.authoring_block is not None:
            prompt_block_payloads.append(self.authoring_block)
        runtime_prompt_groups = route_prompt_blocks(
            prompt_block_payloads,
            ordered_block_ids=(
                prompt_config_for_agent.get("block_ids") if isinstance(prompt_config_for_agent, dict) else None
            ),
        )
        registered_prompt_groups = route_configured_registered_prompt_blocks(
            self.context_blocks_snapshot,
            agent_name=self.agent.name,
            role=self.agent.role,
            prompt_config=prompt_config_for_agent,
            prompt_block_overrides=prompt_block_overrides,
            db_prompt_blocks=self.db_prompt_blocks,
        )
        if self.turn_prompt_reminders:
            runtime_prompt_groups.add_reminders(self.turn_prompt_reminders, name_prefix="memory_reminder")
        prepared_prompt_block_names = add_prompt_block_groups_to_request_context(
            self.request_context,
            runtime_prompt_groups,
            registered_prompt_groups,
        )
        self.request_context.set_prepared_runtime_prompt_block_names(prepared_prompt_block_names)
        self.prepared_active_goal = self.active_goal_task.result()
        if self.prepared_active_goal.duration_ms is not None:
            self.progress.timings["active_goal"] = self.prepared_active_goal.duration_ms
        active_goal_snapshot = self.prepared_active_goal.snapshot
        if active_goal_snapshot is not None:
            add_goal_prompt_blocks(self.request_context, snapshot=active_goal_snapshot)
        self.request_context.goal_mode_active = active_goal_snapshot is not None
        self.persisted_turn_input = _build_persisted_turn_input(
            self.agent_input,
            request_context=self.request_context,
            runtime_prompt_groups=runtime_prompt_groups,
            registered_prompt_groups=registered_prompt_groups,
        )
        # Snapshot for the prepare_request_context cache.
        # None = timed out / failed (mixin skips rebuild); {} = no blocks configured.
        self.request_context.set_db_prompt_block_rows(self.all_db_prompt_blocks)
        self.request_context.set_context_snapshots(
            build_context_snapshot_map(self.agent, self.request_agent_id, self.context_blocks_snapshot)
        )
        (
            self.request_context.system_prompt_request_scope,
            self.request_context.stored_system_prompt,
            self.request_context.core_memory_withdrawal_revision,
            self.request_context.system_prompt_configuration_sha256,
        ) = self.stored_system_prompt_task.result()
        self.request_context.stores_system_prompt = True

    async def _persist_turn(self) -> ChatRunPreparation:
        step_start = time.perf_counter()
        if self.admitted_input is None:
            initial_seq, user_turn_started_at = await reserve_seq_and_persist_user_message(
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                content=self.request.message,
                log_label=self.log_label,
                root_call_id=self.root_call_id,
                user_turn_metadata=self.user_turn_metadata,
                turn_input=self.persisted_turn_input,
                extra_metadata={"retrieval_mode": self.retrieval_mode},
                attachment_ids=self.request.attachment_ids,
                reserved_seq_task=self.seq_reservation_task,
                eval_environment=self.request_context.eval_environment,
            )
        else:
            await ConversationService.complete_admitted_user_message(
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                seq=self.admitted_input.user_seq,
                enrichment_data=self.user_turn_metadata,
                turn_input=self.persisted_turn_input,
            )
            initial_seq, user_turn_started_at = self.admitted_input.initial_seq, self.admitted_input.started_at
        user_seq = initial_seq - 1 if self.admitted_input is None else self.admitted_input.user_seq
        if self.request.retry_failed_turn:
            # The retried message keeps its place in history, before the failed
            # attempt's retained tool results; the run answers it in place.
            self.request_context.recovered_user_message_seq = user_seq
        self.progress.record("persist_user_message", step_start)
        self.progress.record("total", self.preparation_start)
        self.request_context.preparation_timings_ms = self.progress.timings
        return ChatRunPreparation(
            agent_input=self.agent_input,
            capability_query=self.model_message,
            request_context=self.request_context,
            conversation_history=self.conversation_history,
            should_auto_title=self.should_auto_title,
            schedule_memory=self.schedule_memory,
            initial_seq=initial_seq,
            seq_block_end=(
                initial_seq - 1 + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
                if self.admitted_input is None
                else self.admitted_input.seq_block_end
            ),
            user_seq=user_seq,
            user_turn_started_at=user_turn_started_at,
            regenerated_root_agent_event=self.regenerated_root_agent_event,
        )
