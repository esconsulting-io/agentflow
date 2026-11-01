"""Shared background conversation-title generation helpers."""

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from framework.budget.context import BudgetContext, budget_context_scope
from framework.logging.enhanced_logger import get_logger
from framework.services import conversation_title_store
from framework.services.conversation_title_service import ConversationTitleService

logger = get_logger()

# Shared singleton used by conversation endpoints and fire-and-forget title jobs.
title_service = ConversationTitleService()


async def generate_title_background(
    conversation_id: str,
    seed_message: str,
    *,
    user_seq: int | None = None,
    budget_context: BudgetContext | None,
) -> None:
    """Generate and persist a conversation title from a seed message."""
    current = await conversation_title_store.read_state(conversation_id)
    if current is None or current[1].mode == "manual":
        return
    token = await conversation_title_store.claim_refresh(conversation_id, after_seq=current[1].last_user_seq)
    if token is None:
        return
    try:
        async with asyncio.timeout(120):
            with budget_context_scope(budget_context):
                await title_service.generate_title(
                    seed_message, conversation_id, max_length=60, user_seq=user_seq, claim_token=token
                )
    finally:
        await conversation_title_store.release_refresh(conversation_id, token)


def log_title_generation_error(
    conversation_id: str,
    *,
    extra_data: Mapping[str, Any] | None = None,
) -> Callable[[Exception], None]:
    """Return a fire-and-forget error handler for title-generation failures."""
    log_data = {"conversation_id": conversation_id, **dict(extra_data or {})}

    def _log_error(exc: Exception) -> None:
        logger.warning(
            "Conversation title generation failed",
            exc_info=(type(exc), exc, exc.__traceback__),
            event="conversation_title_generation_failed",
            data=log_data,
        )

    return _log_error


async def refresh_title_background(
    conversation_id: str, *, user_seq: int, interval: int, budget_context: BudgetContext | None
) -> None:
    """Refresh independently of the browser, once per conversation across replicas."""
    current = await conversation_title_store.read_state(conversation_id)
    if current is None or current[1].mode == "manual":
        return
    seed = await conversation_title_store.refresh_seed(
        conversation_id,
        after_seq=current[1].last_user_seq,
        through_seq=user_seq,
        interval=interval,
    )
    if seed is None:
        return
    token = await conversation_title_store.claim_refresh(conversation_id, after_seq=current[1].last_user_seq)
    if token is None:
        return
    try:
        # Timeout is shorter than the durable claim; expired workers cannot publish over a new owner.
        async with asyncio.timeout(120):
            with budget_context_scope(budget_context):
                title = await title_service.generate_title(
                    seed,
                    conversation_id,
                    max_length=60,
                    force=True,
                    user_seq=user_seq,
                    claim_token=token,
                )
            if title is None:
                logger.warning(
                    "Conversation title refresh did not publish a title",
                    event="conversation_title_refresh_skipped",
                    data={"conversation_id": conversation_id},
                )
            else:
                logger.info(
                    "Conversation title refreshed",
                    event="conversation_title_refreshed",
                    data={"conversation_id": conversation_id, "user_seq": user_seq},
                )
    finally:
        await conversation_title_store.release_refresh(conversation_id, token)
