"""List and resolve conversation markers and attention."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Path, Query, Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.conversation_cursor import (
    keyset_page,
    scoped_keyset_cursor,
)
from agentflow_core.app.endpoints.conversation_principal import (
    ConversationWriter,
    get_conversation_principal,
)
from agentflow_core.app.endpoints.conversation_views import (
    ConversationAttentionDismissRequest,
    ConversationAttentionDismissResponse,
    ConversationMarkerListResponse,
    _conversation_marker_to_response,
)
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.schemas.conversation_stream import ConversationMarkerResponse
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import (
    ConversationMarkerKind,
    ConversationMarkerState,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal

router = APIRouter()


@router.get(
    "/{conversation_id}/markers",
    response_model=ConversationMarkerListResponse,
)
async def list_conversation_markers(
    request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    kind: ConversationMarkerKind | None = Query(None, description="Optional marker kind filter"),
    state: ConversationMarkerState | None = Query("active", description="Optional marker state filter"),
    limit: int = Query(100, ge=1, le=200, description="Number of markers to return"),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=4096, description="next_cursor of the previous page"),
) -> ConversationMarkerListResponse:
    """List filterable inbox/action markers for a conversation, most recently updated first."""
    await require_conversation_access(conversation_id, current_user.user_id)
    skip = legacy_offset(offset, cursor)
    scope = f"markers:{conversation_id}:{kind}:{state}"
    context, after = scoped_keyset_cursor(request, current_user, scope=scope, cursor=cursor)
    try:
        markers, total = await asyncio.gather(
            ConversationService.list_markers(
                conversation_id,
                user_id=current_user.user_id,
                kind=kind,
                state=state,
                limit=limit + 1,
                after=after,
                legacy_offset=skip,
            ),
            ConversationService.count_markers(
                conversation_id,
                user_id=current_user.user_id,
                kind=kind,
                state=state,
            ),
        )
    except ValueError as e:
        raise ApiError(400, ErrorCode.CONVERSATION_MARKER_FILTER_INVALID, str(e)) from e
    markers, next_cursor = keyset_page(markers, limit, context=context)
    return ConversationMarkerListResponse(
        markers=[_conversation_marker_to_response(marker) for marker in markers],
        total=total,
        limit=limit,
        offset=skip,
        next_cursor=next_cursor,
    )


@router.post(
    "/{conversation_id}/markers/{marker_id}/resolve",
    response_model=ConversationMarkerResponse,
)
async def resolve_conversation_marker(
    conversation_id: str = Path(..., description="The conversation ID"),
    marker_id: str = Path(..., description="The marker ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> ConversationMarkerResponse:
    """Resolve an action marker owned by or visible to the current user."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    marker = await ConversationService.get_marker(marker_id)
    if (
        marker is None
        or marker.conversation_id != conversation_id
        or (marker.user_id is not None and marker.user_id != current_user.user_id)
    ):
        raise ApiError(404, ErrorCode.CONVERSATION_MARKER_NOT_FOUND, f"Conversation marker {marker_id} not found")

    resolved = await ConversationService.resolve_marker(marker_id)
    if resolved is None:
        raise ApiError(404, ErrorCode.CONVERSATION_MARKER_NOT_FOUND, f"Conversation marker {marker_id} not found")
    return _conversation_marker_to_response(resolved)


@router.post(
    "/{conversation_id}/attention/dismiss",
    response_model=ConversationAttentionDismissResponse,
)
async def dismiss_conversation_attention(
    payload: ConversationAttentionDismissRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> ConversationAttentionDismissResponse:
    """Dismiss visible conversation attention banners for the current user."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    resolved_markers = await ConversationService.resolve_attention_markers(
        conversation_id=conversation_id,
        user_id=current_user.user_id,
        marker_ids=payload.marker_ids,
    )
    if resolved_markers is None:
        raise ApiError(404, ErrorCode.CONVERSATION_MARKER_NOT_FOUND, "Conversation attention marker not found")

    return ConversationAttentionDismissResponse(
        markers=[_conversation_marker_to_response(marker) for marker in resolved_markers],
    )
