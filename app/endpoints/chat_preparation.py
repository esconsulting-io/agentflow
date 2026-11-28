"""Chat-run preparation: pre-LLM gather, prompt-block preload, user-message
persistence, context-loading warnings, and history rebuild for agent chat."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
import time
from typing import Any, Literal, NamedTuple

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from app.endpoints.chat_configuration_events import load_regenerated_root_agent_event_best_effort
from app.endpoints.shared import (
    AGENTFLOW_ERROR_CODE_HEADER,
    ERROR_CODE_ALREADY_PROCESSED,
    ERROR_CODE_SEQ_RESERVATION_EXHAUSTED,
    BaseAgentRequest,
    _add_memory_recall_to_turn,
    conflict_error,
    logger,
    prompt_block_payloads_for_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.agents.conversation_memory import (
    MemoryCheckpoint,
    conversation_summary_message,
    is_memory_checkpoint_compatible,
)
from framework.agents.message_seq import message_seq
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
    set_agent_id,
    set_agent_name,
    set_conversation_id,
    set_conversation_metadata,
)
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.base import (
    ATTACHMENT_REFERENCE_IDS_METADATA_KEY,
    EXPERIMENT_ORIGIN_TYPE,
    USER_VISIBLE_CHAT_ORIGIN_TYPES,
    WORKFLOW_CHAT_ORIGIN_TYPE,
    AttachmentLinkingError,
    ConversationData,
    ConversationPartData,
    PromptBlockDefinition,
)
from framework.database.connection import get_database
from framework.evals.context import eval_environment_prompt_catalog_scope
from framework.evals.reference import eval_environment_now, eval_environment_timezone
from framework.execution.attachments import attached_document, build_user_content
from framework.execution.request_preparation import (
    _build_request_context,
    _fetch_user_profile,
    _load_prompt_configs,
    render_local_date_context,
)
from framework.execution.runtime_context import RuntimeContext, StoredSystemPrompt
from framework.goals.metadata import GOAL_METADATA_ACTIVE_ID_KEY, GOAL_METADATA_ACTIVE_STATUS_KEY
from framework.goals.models import GOAL_ACTIVE_STATUSES, GoalSnapshot
from framework.goals.turn_context import (
    GOAL_MODE_PROMPT_BLOCK_NAME,
    add_goal_prompt_blocks,
)
from framework.knowledge.automatic_search import automatic_knowledge_search
from framework.knowledge.query_media import build_retrieval_query_text
from framework.knowledge.retrieval_mode import resolve_retrieval_mode, validate_retrieval_tool_access
from framework.memory.auto_recall import (
    AutoRecallOutcome,
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from framework.memory.recall import build_archival_recall_items
from framework.models.enums import NON_INTERACTIVE_ORIGIN_TYPES
from framework.models.inline_prompt_block import InlinePromptBlock
from framework.models.kb_retrieval_options import RetrievalOptions, resolve_agent_retrieval_options
from framework.models.memory_policy import MemoryPolicy
from framework.observability.metrics import safe_histogram, safe_increment
from framework.personalization import response_preferences_override_block
from framework.prompts.block_registry import CONTEXT_BLOCKS_TIMEOUT_SECONDS, prompt_block_registry
from framework.prompts.context_aggregation import build_llm_input_with_context_tags, build_turn_input_artifact
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    PromptBlockRowsLoadError,
    build_registered_prompt_blocks,
    filter_db_prompt_blocks_for_agent,
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
    runtime_db_prompt_blocks,
)
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.runtime_blocks import (
    add_prompt_block_groups_to_request_context,
    build_user_turn_input_with_runtime_context,
    extract_persisted_runtime_user_context_blocks,
    merge_prompt_block_groups,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
)
from framework.prompts.tasks_overview_snapshot import TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY
from framework.prompts.user_templates import (
    render_prompt_block_templates,
    render_runtime_prompt_block_bodies,
)
from framework.services import agent_chat_runtime
from framework.services.child_notice_receipts import unconsumed_receipt_seqs
from framework.services.conversation_service import ConversationService
from framework.services.conversation_system_prompts import (
    load_conversation_system_prompt,
    request_scope_digest,
    system_prompt_scope,
)
from framework.services.failed_turn_retry import admit_failed_turn_retry
from framework.services.goal_service import GoalService
from framework.services.settings_service import get_settings_service
from framework.services.tenant_llm_service import resolve_vision_model
from framework.utils.async_tasks import fire_and_forget
from framework.utils.datetime_utils import as_utc_naive
from framework.vision.attachment_images import count_attachment_images
from framework.vision.content_parts import extract_text_from_content
from framework.vision.message_formatter import is_ready_vision_file
from tools.conversations._render import format_conversation_recall_best_effort

# Per-task timeouts for the parallel pre-LLM gather. Critical tasks
# (conversation history, attachments) have no timeout; enrichment tasks
# degrade gracefully on timeout so the request proceeds without them.
_GATHER_TIMEOUT_CONTEXT_REFS = 8.0


_GATHER_TIMEOUT_KB_SEARCH = 10.0


_GATHER_TIMEOUT_CONTEXT_BLOCKS = CONTEXT_BLOCKS_TIMEOUT_SECONDS
_SUB_AGENT_PROMPT_BLOCK_WARM_CONCURRENCY = 5


_GATHER_TIMEOUT_ARCHIVAL_RECALL = 5.0


_GATHER_TIMEOUT_CONVERSATION_RECALL = 5.0


_CONVERSATION_START_PROMPT_SNAPSHOT_BLOCKS: dict[str, str] = {
    TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY: "tasks_overview",
}


_GATHER_TIMEOUT_USER_PROFILE = 5.0

_GATHER_TIMEOUT_AUTO_SKIP_PENDING_QUESTIONS = 2.0


# Only mapped preparation steps emit user-visible stream progress. Unmapped timed
# steps still record metrics, but intentionally stay silent.
_PREPARATION_PROGRESS_STATUSES = {
    "history": "Loading conversation...",
    "attachments": "Reading attachments...",
    "context_refs": "Resolving context...",
    "kb_search": "Searching knowledge bases...",
    "archival_recall": "Checking memory...",
    "conversation_recall": "Checking related conversations...",
    "user_profile": "Loading profile...",
    "prompt_block_rows": "Loading instructions...",
    "prompt_configs": "Loading prompt configuration...",
    "prompt_blocks": "Building context...",
}


_CONVERSATION_PART_PKEY_CONSTRAINT = "conversation_parts_pkey"


_CONVERSATION_PART_SEQ_CONSTRAINT = "idx_cp_conversation_seq"


_USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS = 3


_CHAT_PREPARATION_TIMING_METRIC = "chat_preparation.duration_ms"


def _emit_preparation_timing(name: str, duration_ms: float, *, surface: str) -> None:
    safe_histogram(
        _CHAT_PREPARATION_TIMING_METRIC,
        duration_ms,
        tags=[f"step:{name}", f"surface:{surface}"],
    )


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


async def _with_required_timeout(coro, timeout_sec: float, label: str):
    """Run a required pre-LLM dependency with a timeout."""
    try:
        return await asyncio.wait_for(coro, timeout=timeout_sec)
    except asyncio.TimeoutError as exc:
        logger.warning(f"Required pre-LLM task '{label}' timed out after {timeout_sec:.1f}s")
        raise HTTPException(status_code=504, detail=f"Required preparation step timed out: {label}") from exc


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

    load_semaphore = asyncio.Semaphore(_SUB_AGENT_PROMPT_BLOCK_WARM_CONCURRENCY)

    async def _load_one(sub_agent_id: str) -> Any:
        async with load_semaphore:
            return await parent_agent.get_sub_agent(sub_agent_id)

    results = await _with_timeout(
        asyncio.gather(
            *(_load_one(sub_agent_id) for sub_agent_id in sub_agent_ids),
            return_exceptions=True,
        ),
        _GATHER_TIMEOUT_CONTEXT_BLOCKS,
        [],
        "sub_agent_prompt_block_agent_load",
    )
    loaded: list[tuple[str, Any]] = []
    for sub_agent_id, result in zip(sub_agent_ids, results, strict=False):
        if isinstance(result, BaseException):
            logger.warning(f"Could not load sub-agent {sub_agent_id!r} for prompt-block preload: {result}")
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
    build is slow enough that ``_prepare_request_context`` already wraps it in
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
    fallback intact: ``_prepare_request_context`` treats a ``None`` snapshot as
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
            logger.warning(f"Could not warm prompt blocks for sub-agent {sub_agent_id!r}: {result}")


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
                _GATHER_TIMEOUT_CONTEXT_BLOCKS,
                label,
            )
    try:
        with eval_environment_prompt_catalog_scope(eval_environment, is_evaluation=is_evaluation):
            return await _with_timeout(
                build_registered_prompt_blocks(agent.name, **build_kwargs),
                _GATHER_TIMEOUT_CONTEXT_BLOCKS,
                (None, fallback_db_prompt_blocks),
                label,
            )
    except (PromptBlockRowsLoadError, PromptBlockContractError):
        raise
    except Exception as exc:  # noqa: BLE001 - user-placed block failures degrade with a model warning
        logger.warning(f"Prompt block preload failed for agent {agent.name!r}: {exc}")
        return None, fallback_db_prompt_blocks


def _conversation_start_prompt_snapshot_metadata(
    conversation_metadata: dict[str, Any],
    context_blocks_snapshot: Any,
) -> dict[str, str]:
    if not isinstance(context_blocks_snapshot, dict):
        return {}

    metadata: dict[str, str] = {}
    tasks_snapshot = context_blocks_snapshot.get(
        _CONVERSATION_START_PROMPT_SNAPSHOT_BLOCKS[TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY]
    )
    if (
        TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY not in conversation_metadata
        and isinstance(tasks_snapshot, str)
        and tasks_snapshot
        and tasks_snapshot == tasks_snapshot.strip()
    ):
        metadata[TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY] = tasks_snapshot

    return metadata


async def _persist_conversation_start_prompt_snapshots(
    *,
    conversation_id: str,
    metadata: dict[str, str],
) -> None:
    if not metadata:
        return

    try:
        await ConversationService.update_conversation(
            conversation_id,
            metadata=metadata,
            return_updated=False,
        )
    except Exception as exc:  # noqa: BLE001 - prompt snapshot persistence must not break chat preparation
        safe_increment("conversation_start_prompt_snapshot_persist_failed")
        logger.warning(f"Failed to persist conversation-start prompt snapshots: {exc}")


async def _persist_user_message(
    *,
    conversation_id: str,
    message_id: str,
    content: str,
    seq: int,
    log_label: str,
    root_call_id: str | None = None,
    user_turn_metadata: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    turn_input: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
    started_at: datetime,
) -> ConversationPartData:
    """Persist the raw user message and link attachments."""
    try:
        add_message_kwargs: dict[str, Any] = {
            "conversation_id": conversation_id,
            "content": content,
            "seq": seq,
            "part_id": message_id,
            "root_call_id": root_call_id,
            "started_at": started_at,
        }
        if user_turn_metadata is not None:
            add_message_kwargs["enrichment_data"] = user_turn_metadata
        if extra_metadata is not None:
            add_message_kwargs["extra_metadata"] = extra_metadata
        if turn_input is not None:
            add_message_kwargs["turn_input"] = turn_input
        if attachment_ids:
            add_message_kwargs["attachment_ids"] = attachment_ids
        return await ConversationService.add_user_message_part(**add_message_kwargs)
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
        attachment_snapshots = user_turn_metadata.get("attachments") if isinstance(user_turn_metadata, dict) else None
        snapshot_ids = (
            [snapshot.get("file_id") for snapshot in attachment_snapshots if isinstance(snapshot, dict)]
            if isinstance(attachment_snapshots, list)
            else []
        )
        failed_ids = set(e.attachment_ids)
        already_linked_ids = set(e.already_linked_ids)
        requested_ids = set(attachment_ids or [])
        if (
            failed_ids
            and failed_ids == already_linked_ids
            and failed_ids.issubset(requested_ids)
            and failed_ids.issubset(snapshot_ids)
        ):
            reference_metadata = dict(extra_metadata or {})
            existing_reference_ids = reference_metadata.get(ATTACHMENT_REFERENCE_IDS_METADATA_KEY, [])
            if not isinstance(existing_reference_ids, list) or not all(
                isinstance(attachment_id, str) for attachment_id in existing_reference_ids
            ):
                raise HTTPException(status_code=400, detail="Invalid attachment reference metadata") from None
            reference_id_set = {*existing_reference_ids, *already_linked_ids}
            reference_metadata[ATTACHMENT_REFERENCE_IDS_METADATA_KEY] = [
                attachment_id for attachment_id in snapshot_ids if attachment_id in reference_id_set
            ]
            remaining_attachment_ids = [
                attachment_id for attachment_id in attachment_ids or [] if attachment_id not in already_linked_ids
            ]
            logger.info(
                f"Persisting previously linked attachments as user message references "
                f"conversation_id={conversation_id} message_id={message_id} "
                f"reference_attachment_ids={list(e.already_linked_ids)} "
                f"link_attachment_ids={remaining_attachment_ids}"
            )
            return await _persist_user_message(
                conversation_id=conversation_id,
                message_id=message_id,
                content=content,
                seq=seq,
                log_label=log_label,
                root_call_id=root_call_id,
                user_turn_metadata=user_turn_metadata,
                extra_metadata=reference_metadata,
                turn_input=turn_input,
                attachment_ids=remaining_attachment_ids or None,
                started_at=started_at,
            )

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
    root_call_id: str | None = None,
    user_turn_metadata: dict[str, Any] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    turn_input: dict[str, Any] | None = None,
    attachment_ids: list[str] | None = None,
    reserved_seq_task: asyncio.Task[int] | None = None,
    eval_environment: str | None = None,
    accepted_started_at: datetime | None = None,
) -> tuple[int, datetime | None]:
    """Reserve sequence range and persist the user message + link attachments.

    Both the seq reservation and the DB write are awaited to guarantee the
    message is persisted before the agent starts processing.

    Under an eval environment the row is stamped with the environment's frozen
    reference moment instead of the wall clock. The agent's clock is not
    supposed to move during an environment run, and freezing it here -- at the one
    place the value is written -- is what makes the live turn and every later
    rebuild of it render the identical ``<sent_at/>`` anchor. Freezing it at
    read time instead would give the live turn the frozen moment and the
    rebuilt turn the stored wall clock, which is a guaranteed prefix break on
    the very next request.
    """
    started_at = (
        accepted_started_at if accepted_started_at is not None else as_utc_naive(eval_environment_now(eval_environment))
    )
    if reserved_seq_task is not None:
        initial_seq = await reserved_seq_task
    else:
        initial_seq = (
            await ConversationService.reserve_conversation_part_seq_block(conversation_id) if conversation_id else 0
        )

    if conversation_id and message_id:
        seq_to_persist = initial_seq
        for attempt in range(1, _USER_MESSAGE_SEQ_COLLISION_MAX_ATTEMPTS + 1):
            try:
                persisted_part = await _persist_user_message(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    content=content,
                    seq=seq_to_persist,
                    log_label=log_label,
                    root_call_id=root_call_id,
                    user_turn_metadata=user_turn_metadata,
                    extra_metadata=extra_metadata,
                    turn_input=turn_input,
                    attachment_ids=attachment_ids,
                    started_at=started_at,
                )
                initial_seq = seq_to_persist + 1
                persisted_started_at = getattr(persisted_part, "started_at", None)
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
    else:
        persisted_started_at = None

    return initial_seq, persisted_started_at


def _build_persisted_turn_input(
    content: Any,
    *,
    request_context: RuntimeContext,
    runtime_prompt_groups: Any,
    registered_prompt_groups: Any | None = None,
) -> dict[str, Any]:
    """Build hidden replay input for context that is safe to preserve.

    The user-facing transcript remains the raw user message. Replay-safe
    runtime context, such as page and selection, is persisted so future history
    rebuilds can show the model the same user-turn context. Controller-owned
    state, such as active goals, stays out of replay and is reloaded fresh.
    """
    merged_prompt_groups = (
        merge_prompt_block_groups(runtime_prompt_groups, registered_prompt_groups)
        if registered_prompt_groups is not None
        else runtime_prompt_groups
    )
    prefixes = list(merged_prompt_groups.sorted_user_prefixes())
    replay_content = build_user_turn_input_with_runtime_context(
        content,
        prefixes=prefixes,
        context_blocks=extract_persisted_runtime_user_context_blocks(request_context),
    )
    return build_turn_input_artifact(replay_content)


ContextLoadingWarningSource = Literal["context_refs", "knowledge_bases", "memory", "system_prompt"]
ContextLoadingWarningCode = Literal[
    "resolution_failed",
    "resolution_timeout",
    "search_failed",
    "search_timeout",
    "recall_failed",
    "recall_timeout",
    "prompt_blocks_degraded",
    "image_caption_failed",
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
        logger.warning(f"{failure_label} failed (non-fatal): {e}")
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
    conversation_history_for_rewrite: list[dict[str, Any]] | None,
    failure_label: str,
    image_contents: list[dict[str, Any]] | None = None,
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


class _PreparedActiveGoal(NamedTuple):
    snapshot: GoalSnapshot | None
    duration_ms: float | None


async def _prepare_active_goal(
    conversation: ConversationData,
    *,
    conversation_id: str,
    surface: str,
) -> _PreparedActiveGoal:
    """Prepare the goal snapshot that controls tool visibility."""
    if not _conversation_has_agent_active_goal(conversation):
        return _PreparedActiveGoal(snapshot=None, duration_ms=None)
    started_at = time.perf_counter()
    snapshot = await GoalService.get_active_goal(conversation_id)
    duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
    _emit_preparation_timing("active_goal", duration_ms, surface=surface)
    return _PreparedActiveGoal(snapshot=snapshot, duration_ms=duration_ms)


class ChatRunPreparation(NamedTuple):
    agent_input: Any
    capability_query: str
    request_context: RuntimeContext
    conversation_history: Any
    preloaded_last_response: tuple[str, str, str] | None
    should_auto_title: bool
    schedule_memory: bool
    initial_seq: int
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
    user_seq: int
    started_at: datetime | None
    file_contents: list[dict[str, Any]]
    retrieval_mode: str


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
    authorized_file_contents: list[dict[str, Any]] | None = None,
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
        raise HTTPException(status_code=400, detail="No valid attachments found")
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
    initial_seq, started_at = await _reserve_seq_and_persist_user_message(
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
    accepted_request: dict[str, Any],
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
    from framework.services.agent_chat_runtime import conversation_run_freshness

    async with conversation_run_freshness(admission.run_id):
        retrieval_mode = resolve_retrieval_mode(agent.config.retrieval_mode, request.retrieval_mode)
        file_contents = await gather_authorized_attachment_contents(request.attachment_ids, current_user)
        if request.attachment_ids and not file_contents:
            raise HTTPException(status_code=400, detail="No valid attachments found")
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
        raise HTTPException(
            status_code=404,
            detail="Cannot regenerate in a new conversation: the target user message does not exist.",
        )
    target_part = await ConversationService.get_conversation_part(target_part_id)
    if target_part is None or target_part.conversation_id != conversation_id:
        raise HTTPException(
            status_code=404,
            detail=(f"Regenerate target part not found: {target_part_id}"),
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
    return target_part


def _resolve_checkpoint_window(
    agent: Any,
    conversation: Any,
) -> tuple[int | None, MemoryCheckpoint | None]:
    """Check if a compatible memory checkpoint can window the parts query.

    Extracts the checkpoint from the conversation metadata directly
    (no additional DB call). Returns (min_seq, checkpoint). If no
    usable checkpoint exists, both are None.
    """
    try:
        conv_metadata = getattr(conversation, "metadata", None) or {}
        raw = conv_metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
        if not isinstance(raw, dict):
            return None, None

        # Read the validated model, not the raw dict it was parsed from: going
        # back to `raw` re-derives fields whose types the model already
        # guarantees, and lets the two disagree.
        checkpoint = MemoryCheckpoint.model_validate(raw)
        if not checkpoint.summary_text or checkpoint.covered_until_seq <= 0:
            return None, None
        if not is_memory_checkpoint_compatible(
            checkpoint, keep_messages=agent.config.keep_messages, summary_model=None
        ):
            return None, None

        return checkpoint.covered_until_seq, checkpoint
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
    current_user: AuthenticatedPrincipal,
    admitted_input: AdmittedChatInput | None = None,
) -> tuple[Any, tuple[str, str, str] | None, str, bool, ConversationPartData | None]:
    """Rebuild history and handle regenerate-replaced-at cascades.

    Each returned message carries its source part seq under ``_seq``.

    The history-window flag reports whether a memory checkpoint made this a *window*
    of the conversation rather than its full history. Only this function knows
    it — ``_resolve_checkpoint_window`` hands it the window right here — so it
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
        replaced_count = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=target_part.seq,
            preserve_part_id=admitted_input.message_id if admitted_input is not None else None,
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
            if admitted_input is not None:
                # The losing regenerate's admitted message must not linger under the superseded ancestor.
                await ConversationService.mark_conversation_part_replaced(conversation_id, admitted_input.message_id)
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

    preloaded_last_response: tuple[str, str, str] | None = None
    conversation_origin_type = conversation.origin_type
    # On the regenerate path, ``invalidate_memory_checkpoint`` may have just
    # rewritten metadata, and the cached response id may point at a replaced turn.
    if not regenerate_after_user_part_id:
        raw_state = conversation_metadata.get(ConversationService.LAST_RESPONSE_ID_METADATA_KEY)
        preloaded_last_response = ConversationService._deserialize_last_response_state(raw_state)
        if raw_state is not None and preloaded_last_response is None:
            logger.warning(
                "Clearing unreadable persisted response-chain state; restarting chain from canonical history",
                event="chat.response_chain_malformed_state_cleared",
                data={"conversation_id": conversation_id},
            )
            await ConversationService.clear_last_response_id(conversation_id)

    if not is_new_conversation:
        from framework.agents.agent import Agent

        if checkpoint_invalidated:
            checkpoint_min_seq, window_checkpoint = None, None
        else:
            checkpoint_min_seq, window_checkpoint = _resolve_checkpoint_window(
                agent,
                conversation,
            )
            # A window would hide receipts the model must still see verbatim.
            if checkpoint_min_seq is not None and any(
                seq <= checkpoint_min_seq for seq in unconsumed_receipt_seqs(conversation_metadata)
            ):
                checkpoint_min_seq, window_checkpoint = None, None

        try:
            history = await Agent._rebuild_llm_history_from_parts(
                conversation_id,
                parent_call_id=None,
                min_seq=checkpoint_min_seq,
                conversation=conversation if checkpoint_min_seq is None and not checkpoint_invalidated else None,
            )
            if window_checkpoint is not None and history is not None:
                # Synthesized summary carries no DB part seq.
                history.insert(
                    0,
                    conversation_summary_message(window_checkpoint.summary_text, window_checkpoint.summarized_images),
                )
            return (
                history,
                preloaded_last_response,
                conversation_origin_type,
                checkpoint_min_seq is not None,
                regenerated_root_agent_event,
            )
        except ValueError as e:
            logger.warning(
                f"Skipping canonical history for conversation {conversation_id!r} due to integrity validation: {e}"
            )

    return [], preloaded_last_response, conversation_origin_type, False, regenerated_root_agent_event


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


async def _prepare_agent_chat_run(
    *,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    agent: Any,
    request_agent_id: str,
    agent_db_id: str,
    user_settings: dict[str, Any],
    allowed_kb_ids: Any,
    conversation: ConversationData,
    conversation_id: str,
    prepared_active_goal: _PreparedActiveGoal | None,
    message_id: str,
    is_new_conversation: bool,
    origin_type: str,
    origin_metadata: dict[str, Any] | None = None,
    root_call_id: str | None = None,
    preparation_progress_callback: Callable[[str, str], Awaitable[None]] | None = None,
    gather_label: str = "chat",
    kb_failure_label: str = "Knowledge base search",
    context_refs_failure_label: str = "Context reference resolution",
    log_label: str = "agent",
    preflight_started_at: float | None = None,
    preflight_timings_ms: Mapping[str, float] | None = None,
    eval_environment: str | None = None,
    eval_tool_mocks: list[dict[str, Any]] | None = None,
    admitted_input: AdmittedChatInput | None = None,
) -> ChatRunPreparation:
    """Gather turn context, build agent input, and persist the user message.

    With ``admitted_input`` the user message is already committed: preparation
    enriches that row instead of inserting one.
    """
    if admitted_input is not None and (
        admitted_input.conversation_id != conversation_id
        or admitted_input.message_id != message_id
        or admitted_input.root_call_id != root_call_id
        or admitted_input.content != request.message
    ):
        raise ValueError("Admitted chat input does not match its preparation")
    if request.retry_failed_turn and admitted_input is None:
        raise ValueError("A failed-turn retry is prepared only from its admitted input")

    retrieval_options = resolve_agent_retrieval_options(
        agent.config.kb_retrieval_options,
        request.retrieval_options,
        explicit_query_rewrite=(
            request.enable_query_rewrite if "enable_query_rewrite" in request.model_fields_set else None
        ),
    )
    request.retrieval_options = retrieval_options

    preparation_start = time.perf_counter()
    preparation_timings_ms: dict[str, float] = {}
    is_evaluation = eval_environment is not None or origin_type == EXPERIMENT_ORIGIN_TYPE
    timezone_resolution_started_at = time.perf_counter()
    settings_service = await get_settings_service()
    user_timezone = (
        eval_environment_timezone(eval_environment)
        if is_evaluation
        else await settings_service.resolve_user_timezone(
            current_user.user_id,
            client_timezone=request.client_timezone,
            user_settings=user_settings,
        )
    )
    model_message = request.message
    conversation_metadata = conversation.metadata if isinstance(getattr(conversation, "metadata", None), dict) else {}
    set_conversation_id(conversation_id)
    set_conversation_metadata(conversation_metadata)
    ensure_request_cache()
    emitted_preparation_progress: set[str] = set()

    def record_preparation_timing(name: str, started_at: float) -> None:
        duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
        preparation_timings_ms[name] = duration_ms
        _emit_preparation_timing(name, duration_ms, surface=gather_label)

    record_preparation_timing("resolve_user_timezone", timezone_resolution_started_at)

    def log_preparation_progress_failure(name: str, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error(
            "Failed to publish chat preparation progress",
            event="chat_preparation.progress_publish_failed",
            data={
                "step": name,
                "error_type": type(exc).__name__,
                "error_message": str(exc),
            },
            exc_info=(type(exc), exc, exc.__traceback__),
        )

    if preflight_started_at is not None:
        # Endpoint receipt -> preparation start: dedup lock, auth, conversation
        # resolution, replay check, and turn-serialization guard.
        record_preparation_timing("endpoint_preflight", preflight_started_at)
    # Carry endpoint steps through the existing latency-stage pipeline.
    # auth_* dependency timings overlap inside auth_and_agent; these nested
    # diagnostics must not be added together to calculate preflight latency.
    # Steps that did not run for this request are absent, not zero.
    for step_name, duration_ms in (preflight_timings_ms or {}).items():
        preparation_timings_ms[f"preflight.{step_name}"] = duration_ms

    async def timed_preparation_step(name: str, awaitable):
        step_start = time.perf_counter()
        if preparation_progress_callback is not None and name not in emitted_preparation_progress:
            emitted_preparation_progress.add(name)
            status = _PREPARATION_PROGRESS_STATUSES.get(name)
            if status is not None:
                progress_task = asyncio.create_task(
                    preparation_progress_callback(name, status),
                    name=f"{gather_label}_{name}_progress",
                )
                progress_task.add_done_callback(
                    lambda task, step_name=name: log_preparation_progress_failure(step_name, task)
                )
        try:
            return await awaitable
        finally:
            record_preparation_timing(name, step_start)

    def create_preparation_task(name: str, awaitable) -> asyncio.Task[Any]:
        return asyncio.create_task(timed_preparation_step(name, awaitable), name=f"{gather_label}_{name}")

    def timeout_label(name: str) -> str:
        return name if gather_label == "chat" else f"{gather_label} {name}"

    retrieval_mode = (
        admitted_input.retrieval_mode
        if admitted_input is not None
        else resolve_retrieval_mode(agent.config.retrieval_mode, request.retrieval_mode)
    )
    request.retrieval_mode = retrieval_mode
    if retrieval_mode == "tool_calls" and allowed_kb_ids:
        try:
            validate_retrieval_tool_access(
                retrieval_mode,
                allowed_kb_ids,
                agent.resolve_selected_tool_names(
                    request.selected_tools,
                    request_context=RuntimeContext(
                        retrieval_mode=retrieval_mode,
                        eval_environment=eval_environment,
                        memory_enabled=user_settings["capabilities"]["memoryEnabled"],
                    ),
                ),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    defer_kb_search_until_history = bool(allowed_kb_ids and retrieval_options.enable_query_rewrite)

    async def _reserve_input_seq() -> int:
        if admitted_input is not None:
            return admitted_input.initial_seq
        return await ConversationService.reserve_conversation_part_seq_block(conversation_id)

    seq_reservation_task = create_preparation_task("seq_reservation", _reserve_input_seq())

    preflight_active_goal = prepared_active_goal

    async def _resolve_active_goal() -> _PreparedActiveGoal:
        """The goal read takes only ``conversation`` and ``conversation_id``.

        Both are already in hand, so this depends on nothing the gather
        produces and belongs inside it rather than after it. A caller that
        already resolved the goal during preflight short-circuits with no I/O.
        """
        if preflight_active_goal is not None:
            return preflight_active_goal
        return await _prepare_active_goal(
            conversation,
            conversation_id=conversation_id,
            surface=gather_label,
        )

    # Emits its own timing, so it is not wrapped in ``create_preparation_task``;
    # like the recall tasks its result is read back from the handle.
    active_goal_task = asyncio.create_task(_resolve_active_goal(), name=f"{gather_label}_active_goal")

    async def _auto_skip_pending_questions() -> None:
        """Resolve stale pending-question markers ahead of the history rebuild.

        History is the only prep step that reads pending-question state, so the
        skip is chained directly in front of the rebuild. KB search, recall,
        user-profile, and prompt-block loading do not read that state and run
        concurrently with this skip.
        """
        if is_new_conversation or request.regenerate_after_user_part_id:
            return
        step_start = time.perf_counter()
        await _with_timeout(
            agent_chat_runtime.auto_skip_pending_question_requests(
                conversation_id=conversation_id,
                user_id=current_user.user_id,
            ),
            _GATHER_TIMEOUT_AUTO_SKIP_PENDING_QUESTIONS,
            None,
            timeout_label("auto_skip_pending_questions"),
        )
        record_preparation_timing("auto_skip_pending_questions", step_start)

    async def _rebuild_history_after_auto_skip():
        await _auto_skip_pending_questions()
        history, *rest = await timed_preparation_step(
            "history",
            _rebuild_chat_history_for_request(
                request=request,
                agent=agent,
                conversation=conversation,
                conversation_id=conversation_id,
                is_new_conversation=is_new_conversation,
                current_user=current_user,
                admitted_input=admitted_input,
            ),
        )
        if admitted_input is not None and not request.retry_failed_turn:
            # The run supplies the admitted message as its input; history must not repeat it.
            history = [message for message in history if message_seq(message) != admitted_input.user_seq]
        return (history, *rest)

    history_task = asyncio.create_task(_rebuild_history_after_auto_skip(), name=f"{gather_label}_history")

    async def _load_file_contents() -> list[dict[str, Any]]:
        if admitted_input is not None:
            return admitted_input.file_contents
        return await gather_authorized_attachment_contents(request.attachment_ids, current_user)

    file_contents_task = create_preparation_task("attachments", _load_file_contents())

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
            search_knowledge_bases_best_effort(
                allowed_kb_ids,
                message=model_message,
                model=request.model,
                retrieval_options=retrieval_options,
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
        conversation_history, *_ = await asyncio.shield(history_task)
        return await _kb_search_with_timeout(_conversation_history_for_query_rewrite(conversation_history))

    kb_search_awaitable = (
        (_search_kb_with_authorized_history() if defer_kb_search_until_history else _kb_search_with_timeout(None))
        if retrieval_mode != "tool_calls"
        else None
    )
    context_refs_task = create_preparation_task(
        "context_refs",
        _with_timeout(
            _resolve_context_refs(
                request.context_refs,
                failure_label=context_refs_failure_label,
            ),
            _GATHER_TIMEOUT_CONTEXT_REFS,
            ContextResolutionOutcome(
                [],
                _all_context_refs_unavailable(request.context_refs, "timeout"),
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
        ),
    )
    kb_search_task = (
        create_preparation_task("kb_search", kb_search_awaitable) if kb_search_awaitable is not None else None
    )
    # Auto-recall is opt-in: when the matching flag of the run's resolved policy
    # is off, the recall coroutine is never created.
    memory_policy = request.memory_policy
    if memory_policy is None:
        raise ValueError("Chat preparation requires the request's resolved memory policy")
    archival_recall_task = (
        create_preparation_task(
            "archival_recall",
            auto_recall_archival_memory(
                memory_policy=memory_policy,
                user_id=current_user.user_id,
                message=model_message,
                agent_id=agent_db_id,
                timeout_sec=_GATHER_TIMEOUT_ARCHIVAL_RECALL,
                label=f"{gather_label} archival_recall",
            ),
        )
        if memory_policy.archival_auto_recall
        else None
    )
    conversation_recall_task = (
        create_preparation_task(
            "conversation_recall",
            _build_conversation_recall_body(
                memory_policy=memory_policy,
                user_id=current_user.user_id,
                agent_id=agent_db_id,
                query=model_message,
                exclude_conversation_id=conversation_id,
                gather_label=gather_label,
            ),
        )
        if memory_policy.conversation_auto_recall
        else None
    )
    user_profile_task = (
        create_preparation_task(
            "user_profile",
            _with_timeout(_fetch_user_profile(), _GATHER_TIMEOUT_USER_PROFILE, None, timeout_label("user_profile")),
        )
        if not is_evaluation
        else None
    )
    pre_llm_tasks = [
        history_task,
        file_contents_task,
        context_refs_task,
        *([kb_search_task] if kb_search_task is not None else []),
    ]
    # Gathered for cancel-drain safety, but their results are read back from the
    # task handles (below) rather than positionally — a skipped recall is absent
    # from this list, not a ``None`` placeholder.
    handle_read_tasks = [
        *(task for task in (archival_recall_task, conversation_recall_task, user_profile_task) if task is not None),
        active_goal_task,
    ]
    all_db_prompt_blocks_task = create_preparation_task(
        "prompt_block_rows",
        _with_required_timeout(
            load_db_prompt_blocks(None, include_unavailable=True, include_all_dynamic_overrides=False),
            _GATHER_TIMEOUT_CONTEXT_BLOCKS,
            timeout_label("prompt_block_rows"),
        ),
    )
    prompt_configs_task = create_preparation_task(
        "prompt_configs",
        _load_prompt_configs(None if is_evaluation else current_user.user_id),
    )

    async def _load_stored_system_prompt() -> tuple[str, StoredSystemPrompt | None]:
        """The root scope's request digest and stored prompt; the digest needs this turn's goal state."""
        goal_mode_active = (await active_goal_task).snapshot is not None
        request_scope = request_scope_digest(
            knowledge_bases=request.knowledge_bases,
            skills=request.skills,
            artifacts=request.artifacts,
            bound_tools=get_tools(),
            retrieval_mode=request.retrieval_mode,
            goal_mode_active=goal_mode_active,
            system_prompt_blocks=[
                block.model_dump(mode="json") for block in request.prompt_blocks or [] if block.message == "system"
            ],
        )
        stored = await load_conversation_system_prompt(
            conversation_id,
            system_prompt_scope(agent, delegated=False, user_id=current_user.user_id, request_scope=request_scope),
        )
        return request_scope, stored

    stored_system_prompt_task = create_preparation_task("stored_system_prompt", _load_stored_system_prompt())

    async def _build_prompt_block_sources_after_dependencies() -> tuple[Any, list[PromptBlockDefinition]]:
        loaded_prompt_configs, loaded_db_prompt_blocks = await asyncio.gather(
            prompt_configs_task, all_db_prompt_blocks_task
        )
        # Goal mode adds the goal skill and its dependencies to the catalog blocks, and artifact-gated blocks
        # (available_skills, available_artifacts) read this run's resource composition; bind both here, in the
        # task that builds the blocks, from the same goal read the system-prompt scope uses.
        goal_mode_active = (await active_goal_task).snapshot is not None
        bind_goal_mode_active(goal_mode_active)
        await agent.bind_runtime_artifact_types(
            RuntimeContext(
                artifacts=request.artifacts,
                goal_mode_active=goal_mode_active,
                memory_enabled=user_settings["capabilities"]["memoryEnabled"],
            )
        )
        return await _build_prompt_block_sources_for_agent(
            agent,
            prompt_configs=loaded_prompt_configs,
            preload_only=False,
            label=timeout_label("prompt_blocks"),
            db_prompt_blocks=loaded_db_prompt_blocks,
            eval_environment=eval_environment,
            is_evaluation=is_evaluation,
            user_timezone=user_timezone,
            renders_system_prompt=(await stored_system_prompt_task)[1] is None,
        )

    prompt_blocks_task = create_preparation_task("prompt_blocks", _build_prompt_block_sources_after_dependencies())
    fixed_tasks = [
        *pre_llm_tasks,
        prompt_configs_task,
        all_db_prompt_blocks_task,
        prompt_blocks_task,
        seq_reservation_task,
    ]
    gathered = await _gather_or_cancel([*fixed_tasks, *handle_read_tasks, stored_system_prompt_task])
    (
        conv_history_result,
        file_contents,
        context_resolution,
        prompt_configs,
        all_db_prompt_blocks,
        prompt_block_sources,
        _reserved_seq,
    ) = [result for task, result in zip(fixed_tasks, gathered, strict=False) if task is not kb_search_task]
    kb_search = kb_search_task.result() if kb_search_task is not None else KnowledgeSearchOutcome(None, [])
    user_profile = user_profile_task.result() if user_profile_task is not None else None
    archival_recall = archival_recall_task.result() if archival_recall_task is not None else None
    archival_recall_matches = list(archival_recall.matches) if archival_recall is not None else None
    conversation_recall_body, conversation_recall_warnings = (
        conversation_recall_task.result() if conversation_recall_task is not None else (None, [])
    )
    fire_and_forget(
        _warm_sub_agent_prompt_blocks(
            agent,
            all_db_prompt_blocks,
            eval_environment=eval_environment,
            is_evaluation=is_evaluation,
            user_timezone=user_timezone,
        ),  # type: ignore[arg-type]
        description="sub_agent_prompt_block_warm",
    )

    (
        conversation_history,
        preloaded_last_response,
        conversation_origin_type,
        history_windowed,
        regenerated_root_agent_event,
    ) = conv_history_result  # type: ignore[misc]
    should_auto_title = _should_auto_title(conversation_origin_type)
    automated_turn = _resolve_automated_turn(request, conversation_origin_type)
    schedule_memory = not automated_turn and not is_evaluation
    context_blocks_snapshot, db_prompt_blocks = prompt_block_sources  # type: ignore[misc]
    snapshot_metadata = _conversation_start_prompt_snapshot_metadata(
        conversation_metadata=conversation_metadata,
        context_blocks_snapshot=context_blocks_snapshot,
    )
    if snapshot_metadata:
        fire_and_forget(
            _persist_conversation_start_prompt_snapshots(
                conversation_id=conversation_id,
                metadata=snapshot_metadata,
            ),
            description="conversation-start prompt snapshot persistence",
        )
    all_entities = context_resolution.entities
    kb_results = kb_search.results
    # The root agent's registered-block snapshot is ``None`` only when the
    # build timed out or raised (a successful build always returns a dict,
    # possibly empty). Treat that — and a degraded prompt-config / db-block
    # load that feeds it — as silent system-prompt degradation worth warning
    # the model about, so it doesn't answer as if its full instructions loaded.
    context_loading_warnings = [
        *context_resolution.warnings,
        *kb_search.warnings,
        *auto_recall_warnings("Saved memories", archival_recall),
        *conversation_recall_warnings,
    ]
    if context_blocks_snapshot is None:
        context_loading_warnings.append(
            ContextLoadingWarning(
                source="system_prompt",
                code="prompt_blocks_degraded",
                message="Part of the agent's configured system prompt could not be loaded for this turn.",
            )
        )
    if request.attachment_ids and not file_contents:
        raise HTTPException(status_code=400, detail="No valid attachments found")

    await _use_vision_model_for_images(request, file_contents, conversation_history or [], current_user)
    llm_input, user_turn_metadata = _prepare_enriched_llm_input(
        request,
        message=model_message,
        kb_results=kb_results,
        kb_chunk_limit=retrieval_options.context_chunk_limit,
        file_contents=file_contents,
        all_entities=all_entities,
        unavailable=context_resolution.unavailable,
    )

    if user_turn_metadata is None:
        user_turn_metadata = {}
    user_turn_metadata["automated"] = automated_turn
    user_turn_metadata["regenerated"] = request.regenerate_after_user_part_id is not None

    turn_prompt_reminders: list[str] = []
    user_turn_metadata = _add_memory_recall_to_turn(
        archival_recall_matches,
        conversation_recall_body,
        turn_prompt_reminders,
        user_turn_metadata,
        recall_owner_user_id=current_user.user_id,
    )
    context_warning_block = context_loading_warning_block(context_loading_warnings)
    if context_warning_block is not None:
        turn_prompt_reminders.append(context_warning_block)
        if user_turn_metadata is None:
            user_turn_metadata = {}
        user_turn_metadata["context_warnings"] = [warning.as_payload() for warning in context_loading_warnings]

    agent_input = build_user_content(
        enriched_text=llm_input,
        file_contents=file_contents,
        image_detail=request.image_detail,
    )
    step_start = time.perf_counter()
    # Remember this turn's client timezone so the user's headless runs, SDK
    # calls, and scheduled jobs — which send none — can resolve one.
    if not is_evaluation:
        settings_service.capture_client_timezone(
            current_user.user_id,
            client_timezone=request.client_timezone,
            user_settings=user_settings,
        )
    request_context = _build_request_context(
        current_user=current_user,
        user_settings=user_settings,
        user_timezone=user_timezone,
        user_profile=user_profile,
        prompt_configs=prompt_configs,
        session_context=request.session_context,
    )
    record_preparation_timing("build_request_context", step_start)
    if is_evaluation:
        from framework.evals.actor import eval_actor_email, eval_actor_name

        request_context.user_name = eval_actor_name()
        request_context.user_email = eval_actor_email()
        request_context.user_company = None
    # Automatic recall resolves this agent's assignments for enrichment only.
    # Keep the run's explicit/signed ceiling separate so children use their own
    # assignments when the caller omitted a KB selection.
    request_context.knowledge_bases = list(request.knowledge_bases) if request.knowledge_bases is not None else None
    request_context.knowledge_base_scope = get_knowledge_base_scope()
    request_context.retrieval_mode = retrieval_mode
    from framework.vision.slide_selection import build_automatic_slide_context

    request_context.slide_context = build_automatic_slide_context(request.message, file_contents, kb_results)
    request_context.skills = list(request.skills) if request.skills is not None else None
    request_context.artifacts = list(request.artifacts) if request.artifacts is not None else None
    request_context.automated = automated_turn
    request_context.interactive_client = resolve_interactive_client(
        principal_kind=current_user.principal_kind,
        automated=automated_turn,
        origin_type=conversation_origin_type,
        requested_interactive=False if request._non_interactive_client else None,
    )
    request_context.origin_type = conversation_origin_type
    request_context.history_windowed = history_windowed
    request_context.eval_environment = eval_environment
    request_context.eval_tool_mocks = [] if eval_tool_mocks is None else eval_tool_mocks
    if user_timezone and (local_date := render_local_date_context(user_timezone, eval_environment=eval_environment)):
        request_context.add_runtime_prompt_block("local_date", local_date)
    if eval_environment is not None:
        from framework.evals.reference import eval_environment_guidance

        reminder = eval_environment_guidance(eval_environment)
        if reminder is not None:
            request_context.add_user_prompt_blocks(reminders=[reminder])
    response_preference_overrides = {
        field: value
        for field in ("voice", "style", "verbosity")
        if (value := getattr(request, field, None)) is not None
    }
    if response_preference_overrides:
        request_context.set_agent_response_preferences(response_preference_overrides)
        if override_block := response_preferences_override_block(
            voice=agent.config.voice,
            style=agent.config.style,
            verbosity=agent.config.verbosity,
            overrides=request_context.agent_response_preferences,
        ):
            request_context.add_runtime_prompt_block("response_preferences_override", override_block)
    request_context.set_memory_policy(memory_policy)
    if archival_recall_matches:
        request_context.set_archival_recall_items(build_archival_recall_items(archival_recall_matches))
    # The root agent's registered-block overrides must use the already-scoped
    # rows from its prompt-block build. Using all tenant rows lets a same-named
    # block owned by another agent replace this agent's saved body.
    raw_prompt_block_overrides = registered_prompt_block_overrides(db_prompt_blocks)
    if is_evaluation:
        raw_prompt_block_overrides = {
            name: override
            for name, override in raw_prompt_block_overrides.items()
            if prompt_block_registry.is_evaluation_enabled(name)
        }
    prompt_block_overrides = render_prompt_block_templates(
        raw_prompt_block_overrides,
        agent_name=agent.name,
        request_context=request_context,
    )
    if isinstance(context_blocks_snapshot, dict):
        for block_name, override in prompt_block_overrides.items():
            if override.type == "dynamic" and override.body is not None:
                context_blocks_snapshot[block_name] = override.body
        if is_evaluation:
            context_blocks_snapshot = {
                name: body
                for name, body in context_blocks_snapshot.items()
                if prompt_block_registry.is_evaluation_enabled(name)
            }
    if raw_prompt_block_overrides:
        # The context carries RAW template bodies: each consuming agent
        # (this root agent here, sub-agents in ``_prepare_request_context``)
        # renders them exactly once with its own name and values.
        request_context.set_prompt_block_overrides(raw_prompt_block_overrides)
    prompt_config_for_agent = _prompt_config_for_agent(prompt_configs, agent)
    prompt_block_payloads: list[PromptBlockDefinition | InlinePromptBlock] = [
        *render_runtime_prompt_block_bodies(
            runtime_db_prompt_blocks(db_prompt_blocks, prompt_config=prompt_config_for_agent),
            rendered_overrides=prompt_block_overrides,
            agent_name=agent.name,
            request_context=request_context,
        ),
        *await prompt_block_payloads_for_principal(request.prompt_blocks, current_principal=current_user),
    ]
    runtime_prompt_groups = route_prompt_blocks(
        prompt_block_payloads,
        ordered_block_ids=(
            prompt_config_for_agent.get("block_ids") if isinstance(prompt_config_for_agent, dict) else None
        ),
    )
    registered_prompt_groups = route_configured_registered_prompt_blocks(
        context_blocks_snapshot,
        agent_name=agent.name,
        role=agent.role,
        prompt_config=prompt_config_for_agent,
        prompt_block_overrides=prompt_block_overrides,
        db_prompt_blocks=db_prompt_blocks,
    )
    if turn_prompt_reminders:
        runtime_prompt_groups.add_reminders(turn_prompt_reminders, name_prefix="memory_reminder")
    prepared_prompt_block_names = add_prompt_block_groups_to_request_context(
        request_context,
        runtime_prompt_groups,
        registered_prompt_groups,
    )
    request_context.set_prepared_runtime_prompt_block_names(prepared_prompt_block_names)
    prepared_active_goal = active_goal_task.result()
    if prepared_active_goal.duration_ms is not None:
        preparation_timings_ms["active_goal"] = prepared_active_goal.duration_ms
    active_goal_snapshot = prepared_active_goal.snapshot
    if active_goal_snapshot is not None:
        add_goal_prompt_blocks(request_context, snapshot=active_goal_snapshot)
    request_context.goal_mode_active = active_goal_snapshot is not None
    persisted_turn_input = _build_persisted_turn_input(
        agent_input,
        request_context=request_context,
        runtime_prompt_groups=runtime_prompt_groups,
        registered_prompt_groups=registered_prompt_groups,
    )
    # Snapshot for the _prepare_request_context cache.
    # None = timed out / failed (mixin skips rebuild); {} = no blocks configured.
    request_context.set_db_prompt_block_rows(all_db_prompt_blocks)
    request_context.set_context_snapshots(build_context_snapshot_map(agent, request_agent_id, context_blocks_snapshot))
    request_context.system_prompt_request_scope, request_context.stored_system_prompt = (
        stored_system_prompt_task.result()
    )
    request_context.stores_system_prompt = True

    step_start = time.perf_counter()
    if admitted_input is None:
        initial_seq, user_turn_started_at = await _reserve_seq_and_persist_user_message(
            conversation_id=conversation_id,
            message_id=message_id,
            content=request.message,
            log_label=log_label,
            root_call_id=root_call_id,
            user_turn_metadata=user_turn_metadata,
            turn_input=persisted_turn_input,
            extra_metadata={"retrieval_mode": retrieval_mode},
            attachment_ids=request.attachment_ids,
            reserved_seq_task=seq_reservation_task,
            eval_environment=request_context.eval_environment,
        )
    else:
        await ConversationService.complete_admitted_user_message(
            conversation_id=conversation_id,
            message_id=message_id,
            seq=admitted_input.user_seq,
            enrichment_data=user_turn_metadata,
            turn_input=persisted_turn_input,
        )
        initial_seq, user_turn_started_at = admitted_input.initial_seq, admitted_input.started_at
    user_seq = initial_seq - 1 if admitted_input is None else admitted_input.user_seq
    if request.retry_failed_turn:
        # The retried message keeps its place in history, before the failed
        # attempt's retained tool results; the run answers it in place.
        request_context.recovered_user_message_seq = user_seq
    record_preparation_timing("persist_user_message", step_start)
    record_preparation_timing("total", preparation_start)
    request_context.preparation_timings_ms = preparation_timings_ms
    return ChatRunPreparation(
        agent_input=agent_input,
        capability_query=model_message,
        request_context=request_context,
        conversation_history=conversation_history,
        preloaded_last_response=preloaded_last_response,
        should_auto_title=should_auto_title,
        schedule_memory=schedule_memory,
        initial_seq=initial_seq,
        user_seq=user_seq,
        user_turn_started_at=user_turn_started_at,
        regenerated_root_agent_event=regenerated_root_agent_event,
    )
