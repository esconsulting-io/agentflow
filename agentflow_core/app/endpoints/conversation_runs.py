"""List, read and stream conversation runs."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.conversation_cursor import (
    keyset_page,
    scoped_keyset_cursor,
)
from agentflow_core.app.endpoints.conversation_principal import get_conversation_principal
from agentflow_core.app.endpoints.conversation_views import ConversationRunListResponse, conversation_run_to_response
from agentflow_core.app.endpoints.detached_stream import (
    detached_run_subscriber_attached,
    detached_run_subscriber_detached,
    detached_run_subscriber_refresh,
)
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.sse_event_shapes import stream_detached_event
from agentflow_core.app.schemas.conversation_stream import ConversationRunResponse
from agentflow_core.app.sse_admission import acquire_sse_slot_or_503
from agentflow_core.conversation_access import verify_conversation_access
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import (
    ConversationRunData,
    ConversationRunStatus,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.streaming.response import create_sse_response
from agentflow_core.streaming.run_contract import RUN_SSE_MEDIA
from agentflow_core.streaming.run_event_journal import RunEventJournal, RunReplayExpired
from agentflow_core.utils.redis_pool import get_blocking_redis

router = APIRouter()


@router.get(
    "/{conversation_id}/runs",
    response_model=ConversationRunListResponse,
)
async def list_conversation_runs(
    request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    status: ConversationRunStatus | None = Query(None, description="Optional run status filter"),
    limit: int = Query(50, ge=1, le=100, description="Number of runs to return"),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=4096, description="next_cursor of the previous page"),
) -> ConversationRunListResponse:
    """List durable execution lifecycle rows for a conversation, most recently updated first."""
    await require_conversation_access(conversation_id, current_user.user_id)
    skip = legacy_offset(offset, cursor)
    context, after = scoped_keyset_cursor(
        request, current_user, scope=f"runs:{conversation_id}:{status}", cursor=cursor
    )
    try:
        runs, total = await asyncio.gather(
            ConversationService.list_runs(
                conversation_id, status=status, limit=limit + 1, after=after, legacy_offset=skip
            ),
            ConversationService.count_runs(conversation_id, status=status),
        )
    except ValueError as e:
        raise ApiError(400, ErrorCode.CONVERSATION_RUN_FILTER_INVALID, str(e)) from e
    runs, next_cursor = keyset_page(runs, limit, context=context)
    return ConversationRunListResponse(
        runs=[conversation_run_to_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=skip,
        next_cursor=next_cursor,
    )


@router.get(
    "/{conversation_id}/runs/{run_id}",
    response_model=ConversationRunResponse,
)
async def get_conversation_run(
    conversation_id: str = Path(..., description="The conversation ID"),
    run_id: str = Path(..., description="The run ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationRunResponse:
    run = await read_accessible_run(run_id, current_user, conversation_id=conversation_id)
    return conversation_run_to_response(run)


async def read_accessible_run(
    run_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    conversation_id: str | None = None,
) -> ConversationRunData:
    if conversation_id is not None:
        await require_conversation_access(conversation_id, current_user.user_id)
    run = await ConversationService.get_run(run_id)
    if run is None or (conversation_id is not None and run.conversation_id != conversation_id):
        raise ApiError(404, ErrorCode.CONVERSATION_RUN_NOT_FOUND, f"Conversation run {run_id} not found")
    if conversation_id is None:
        await require_conversation_access(run.conversation_id, current_user.user_id)
    return run


@router.get(
    "/{conversation_id}/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": RUN_SSE_MEDIA}}},
)
async def stream_run_events(
    conversation_id: str,
    run_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    after: str | None = Query(None, max_length=256),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID", max_length=256)] = None,
):
    """Replay retained public frames, then follow the same run across workers."""
    run = await read_accessible_run(run_id, current_user, conversation_id=conversation_id)
    return await create_run_event_stream(run, current_user, after=after, last_event_id=last_event_id)


async def create_run_event_stream(
    run: ConversationRunData,
    current_user: AuthenticatedPrincipal,
    *,
    after: str | None,
    last_event_id: str | None,
) -> StreamingResponse:
    conversation_id = run.conversation_id
    run_id = run.id
    if not run.root_call_id:
        raise ApiError(404, ErrorCode.CONVERSATION_RUN_NOT_FOUND, "Conversation run not found")
    root = run.root_call_id
    if after is not None and last_event_id is not None and after != last_event_id:
        raise ApiError(400, ErrorCode.CONVERSATION_RUN_CURSOR_INVALID, "Run event cursors disagree")
    redis = await get_blocking_redis()  # the reader blocks in XREAD
    if redis is None:
        raise ApiError(503, ErrorCode.CONVERSATION_RUN_EVENTS_UNAVAILABLE, "Run event storage is unavailable")
    journal = RunEventJournal(redis, current_user.tenant_name, conversation_id, root)
    try:
        offset = journal.parse_cursor(after if after is not None else last_event_id)
        finished = await journal.check_cursor(offset)
    except RunReplayExpired as exc:
        raise ApiError(
            410, ErrorCode.CONVERSATION_RUN_EVENTS_EXPIRED, "Run event history expired. Read the conversation snapshot."
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.CONVERSATION_RUN_CURSOR_INVALID, str(exc)) from exc
    except (RedisError, TimeoutError) as exc:
        raise ApiError(503, ErrorCode.CONVERSATION_RUN_EVENTS_UNAVAILABLE, "Run event storage is unavailable") from exc

    async def events():
        if finished:
            return
        token = await detached_run_subscriber_attached(root)

        async def renew(idle: bool) -> None:
            await detached_run_subscriber_refresh(root, token)
            if idle:
                current = await ConversationService.get_run(run_id)
                if current is None or current.status in {"completed", "cancelled", "failed"}:
                    raise RunReplayExpired()

        async def can_read() -> bool:
            return await verify_conversation_access(conversation_id, current_user.user_id)

        try:
            async for frame in journal.frames(offset, renew=renew, can_read=can_read):
                # The authorized route also identifies frames retained by older writers.
                yield {**frame, "run_id": run_id, "conversation_id": conversation_id}
        except (RedisError, TimeoutError, RunReplayExpired):
            yield stream_detached_event(root_call_id=root, conversation_id=conversation_id, reason="replay_unavailable")
        finally:
            await detached_run_subscriber_detached(root, token)

    lease = await acquire_sse_slot_or_503(tenant_id=current_user.tenant_name, user_id=current_user.user_id)
    return create_sse_response(events(), cancel_on_disconnect=False, sse_lease=lease, journaled=True)
