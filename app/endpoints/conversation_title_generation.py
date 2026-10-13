"""Shared background conversation-title generation helpers."""

from collections.abc import Callable, Mapping
from typing import Any

from framework.budget.context import BudgetContext, budget_context_scope
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_title_service import ConversationTitleService

logger = get_logger()

# Shared singleton used by conversation endpoints and fire-and-forget title jobs.
title_service = ConversationTitleService()


async def generate_title_background(
    conversation_id: str, seed_message: str, *, budget_context: BudgetContext | None
) -> None:
    """Generate and persist a conversation title from a seed message."""
    with budget_context_scope(budget_context):
        title = await title_service.generate_title(seed_message, conversation_id, max_length=60)
    if not title:
        logger.warning(
            "Conversation title generation returned no title",
            event="conversation_title_generation_empty",
            data={"conversation_id": conversation_id},
        )
        return
    logger.info(
        "Conversation title generation completed",
        event="conversation_title_generation_completed",
        data={"conversation_id": conversation_id},
    )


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
