"""Tenant-visible evaluation conversations, paged by keyset cursor."""

import asyncio
from typing import Annotated

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request as StarletteRequest

from agentflow_core.app.endpoints.conversation_cursor import (
    conversation_cursor_context,
    decode_conversation_cursor,
    encode_conversation_cursor,
)
from agentflow_core.app.endpoints.conversation_views import ConversationSummary, _conversation_summary_payload
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import require_user_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE
from agentflow_core.database.conversation_pages import ConversationPageFilters, ConversationPagePosition
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY, AuthenticatedPrincipal
from agentflow_core.models.legacy_paging import DeprecatedOffset


class EvaluationConversationListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversations: list[ConversationSummary]
    total: int
    limit: int
    offset: DeprecatedOffset = 0
    has_more: bool
    next_cursor: str | None = None


async def list_evaluation_conversations(
    request: StarletteRequest,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationConversationListResponse:
    """List the tenant's evaluation conversations, most recently active first; every tenant user reads all of them."""
    require_user_principal(
        current_user,
        detail="Evaluation conversations require a user principal.",
    )
    skip = legacy_offset(offset, cursor)
    filters = ConversationPageFilters(
        user_id=current_user.user_id,
        viewer_user_id=current_user.user_id,
        attention_user_id=current_user.user_id,
        owner_user_id=EVALUATION_SERVICE_IDENTITY.user_id,
        origin_type=EXPERIMENT_ORIGIN_TYPE,
    )
    context = conversation_cursor_context(
        request, current_user, scope="evaluation-conversations", filters=filters, visibility=None
    )
    after = decode_conversation_cursor(cursor, context=context) if cursor is not None else None
    page, total = await asyncio.gather(
        ConversationService.list_conversation_page(filters=filters, limit=limit, after=after, legacy_offset=skip),
        ConversationService.count_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            owner_user_id=EVALUATION_SERVICE_IDENTITY.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
        ),
    )
    next_cursor = None
    if page.has_more:
        anchor = page.conversations[-1]
        next_cursor = encode_conversation_cursor(
            ConversationPagePosition(anchor.updated_at, anchor.id), context=context
        )
    return EvaluationConversationListResponse(
        conversations=[ConversationSummary(**_conversation_summary_payload(item)) for item in page.conversations],
        total=total,
        limit=limit,
        offset=skip,
        has_more=page.has_more,
        next_cursor=next_cursor,
    )
