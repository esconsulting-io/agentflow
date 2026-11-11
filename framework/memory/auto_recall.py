"""Best-effort automatic recall shared by direct and delegated agent runs.

Callers own the policy decision: they schedule a recall only when the policy's matching auto-recall flag is on, so
a disabled recall creates no task. These functions apply the policy's limits and thresholds.
"""

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

from framework.cancellation import OperationCancelled
from framework.database.base import EXPERIMENT_ORIGIN_TYPE, ConversationRecallMatch
from framework.logging.enhanced_logger import get_logger
from framework.memory.recall import ArchivalRecallMatch
from framework.models.enums import NON_INTERACTIVE_ORIGIN_TYPE_FILTER
from framework.models.memory_policy import MemoryPolicy
from framework.security.redaction import redact_text

logger = get_logger()

CONVERSATION_RECALL_OVERFETCH_BUFFER = 3
RecallMatch = TypeVar("RecallMatch")


async def _run_optional_recall(
    recall: Awaitable[list[RecallMatch] | None],
    *,
    timeout_sec: float | None,
    user_id: str,
    agent_id: str | None,
    scope: str,
    query_len: int,
    label: str,
) -> list[RecallMatch] | None:
    try:
        if timeout_sec is None:
            return await recall
        return await asyncio.wait_for(recall, timeout=timeout_sec)
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except TimeoutError:
        logger.warning(
            f"{scope.title()} memory recall timed out (non-fatal): {label}",
            event="memory_recall_timeout",
            data={
                "user_id": user_id,
                "agent_id": agent_id,
                "scope": scope,
                "query_len": query_len,
                "timeout_sec": timeout_sec,
                "label": label,
            },
        )
    except Exception as exc:  # noqa: BLE001 - optional recall must not fail the run
        logger.warning(
            "memory recall failed (non-fatal)",
            event="memory_recall_failure",
            data={
                "user_id": user_id,
                "agent_id": agent_id,
                "scope": scope,
                "query_len": query_len,
                "error_type": type(exc).__name__,
                "error": redact_text(str(exc)),
                "label": label,
            },
        )
    return None


async def auto_recall_archival_memory(
    *,
    memory_policy: MemoryPolicy,
    user_id: str,
    message: str | None,
    agent_id: str | None = None,
    timeout_sec: float | None = None,
    label: str = "archival_recall",
) -> list[ArchivalRecallMatch] | None:
    if not message or not message.strip():
        return None

    from framework.memory.memory_service import recall_archival_matches

    async def _recall() -> list[ArchivalRecallMatch] | None:
        recall = await recall_archival_matches(
            user_id,
            message,
            agent_id=agent_id,
            limit=memory_policy.archival_limit,
            min_score=memory_policy.min_score,
        )
        return recall.matches if recall is not None and recall.matches else None

    return await _run_optional_recall(
        _recall(),
        timeout_sec=timeout_sec,
        user_id=user_id,
        agent_id=agent_id,
        scope="archival",
        query_len=len(message),
        label=label,
    )


async def auto_recall_conversations(
    *,
    memory_policy: MemoryPolicy,
    user_id: str,
    agent_id: str,
    query: str,
    exclude_conversation_id: str | None = None,
    timeout_sec: float | None = None,
    label: str = "conversation_recall",
) -> list[ConversationRecallMatch] | None:
    if not query.strip():
        return None

    from framework.services.conversation_service import ConversationService

    return await _run_optional_recall(
        # Keyword ranks use the search service's default cutoff, not archival similarity.
        ConversationService.search_conversations_for_recall(
            query,
            user_id=user_id,
            agent_id=agent_id,
            limit=memory_policy.conversation_limit + CONVERSATION_RECALL_OVERFETCH_BUFFER,
            exclude_origin_type=f"{NON_INTERACTIVE_ORIGIN_TYPE_FILTER},{EXPERIMENT_ORIGIN_TYPE}",
            exclude_conversation_id=exclude_conversation_id,
        ),
        timeout_sec=timeout_sec,
        user_id=user_id,
        agent_id=agent_id,
        scope="conversation",
        query_len=len(query),
        label=label,
    )
