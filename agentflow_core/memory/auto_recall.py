"""Automatic recall before an agent run, shared by direct and delegated runs.

Callers own the policy decision: they schedule a recall only when the policy's matching auto-recall flag is on, so
a disabled recall creates no task. These functions apply the policy's limits and thresholds. A recall that fails or
times out does not fail the run: its outcome names the failure so the caller can tell the model the context is
missing (chat surfaces it as a context-loading warning).

Recall is always for one owning user. A run without a user (``user_id`` is ``None``) recalls nothing and issues no
query: memory has no unowned rows, and an ``owner_user_id IS NULL`` filter must never stand in for "this user".
"""

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass, replace
from typing import Generic, Literal, TypeVar

from agentflow_core.cancellation import OperationCancelled
from agentflow_core.conversations import recall
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE, ConversationRecallMatch
from agentflow_core.execution_contract import NON_INTERACTIVE_ORIGIN_TYPE_FILTER
from agentflow_core.memory.memory_service import recall_archival_matches
from agentflow_core.memory.provenance import accessible_memory_sources
from agentflow_core.memory.recall import MemoryRecallMatch
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()

CONVERSATION_RECALL_OVERFETCH_BUFFER = 3
RecallMatch = TypeVar("RecallMatch")
AutoRecallFailure = Literal["failed", "timed_out"]


@dataclass(frozen=True, slots=True)
class AutoRecallOutcome(Generic[RecallMatch]):
    """What an automatic recall found, or why it found nothing: ``failure`` is set when the recall did not run."""

    matches: tuple[RecallMatch, ...]
    failure: AutoRecallFailure | None = None


async def _run_auto_recall(
    recall: Awaitable[list[RecallMatch]],
    *,
    timeout_sec: float | None,
    user_id: str,
    agent_id: str | None,
    scope: str,
    query_len: int,
    label: str,
) -> AutoRecallOutcome[RecallMatch]:
    try:
        if timeout_sec is None:
            return AutoRecallOutcome(tuple(await recall))
        return AutoRecallOutcome(tuple(await asyncio.wait_for(recall, timeout=timeout_sec)))
    except OperationCancelled:
        raise
    except TimeoutError:
        logger.warning(
            f"{scope.title()} memory recall timed out: {label}",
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
        return AutoRecallOutcome((), failure="timed_out")
    except Exception as exc:  # noqa: BLE001 - the outcome reports the failure; the run continues without it
        logger.warning(
            f"{scope.title()} memory recall failed: {label}",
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
            exc_info=True,
        )
        return AutoRecallOutcome((), failure="failed")


async def auto_recall_archival_memory(
    *,
    memory_policy: MemoryPolicy,
    user_id: str | None,
    message: str | None,
    agent_id: str | None = None,
    timeout_sec: float | None = None,
    label: str = "archival_recall",
) -> AutoRecallOutcome[MemoryRecallMatch]:
    if user_id is None or not message or not message.strip():
        return AutoRecallOutcome(())

    async def _recall() -> list[MemoryRecallMatch]:
        recall = await recall_archival_matches(
            user_id,
            message,
            agent_id=agent_id,
            limit=memory_policy.archival_limit,
            min_score=memory_policy.min_score,
        )
        matches = recall.matches if recall is not None else []
        sources = await accessible_memory_sources(user_id, [match.source_conversation_id for match in matches])
        return [
            replace(
                match,
                source_conversation_id=(
                    match.source_conversation_id if match.source_conversation_id in sources else None
                ),
            )
            for match in matches
        ]

    return await _run_auto_recall(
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
    user_id: str | None,
    agent_id: str,
    query: str,
    exclude_conversation_id: str | None = None,
    timeout_sec: float | None = None,
    label: str = "conversation_recall",
) -> AutoRecallOutcome[ConversationRecallMatch]:
    if user_id is None or not query.strip():
        return AutoRecallOutcome(())

    return await _run_auto_recall(
        # Keyword ranks use the search service's default cutoff, not archival similarity.
        recall.search_conversations_for_recall(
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
