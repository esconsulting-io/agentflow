"""Persistence helpers for Agent — history rebuild and segment recording."""

from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import ExecutionContext
from framework.services.execution_service import ExecutionService

logger = get_logger()


class PersistenceMixin:
    """Mixin providing conversation history rebuild and segment persistence."""

    @staticmethod
    async def _rebuild_llm_history_from_parts(
        conversation_id: str,
        parent_call_id: str | None = None,
        include_seq_map: bool = False,
        min_seq: int | None = None,
    ) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[int | None]]:
        """Rebuild LLM-compatible conversation history from conversation_parts.

        Delegates to ``framework.agents.history_rebuilder.rebuild()`` which
        breaks the reconstruction into independently testable stages.

        If min_seq is provided, only parts with seq > min_seq are loaded.
        """
        from framework.agents.history_rebuilder import rebuild

        return await rebuild(conversation_id, parent_call_id, include_seq_map, min_seq=min_seq)

    async def _record_text_segment_safe(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        content: str,
        seq: int | None,
        phase: str,
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        """Persist assistant text segment and continue on persistence failure."""
        if not context.conversation_id:
            return
        try:
            await ExecutionService.record_text_segment(
                conversation_id=context.conversation_id,
                call_id=context.call_id,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                content=content,
                seq=seq,
                extra_metadata=extra_metadata,
            )
        except Exception as e:
            logger.error(
                "record_text_segment (%s) failed: %s | conv=%s call=%s seq=%s len=%d",
                phase,
                e,
                context.conversation_id,
                context.call_id,
                seq,
                len(content),
                exc_info=True,
            )

    async def _record_reasoning_segment_safe(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        content: str,
        seq: int | None,
        fallback_content_seq: int | None,
        phase: str,
    ) -> None:
        """Persist reasoning text with the same metadata contract everywhere."""
        if not content:
            return
        reasoning_seq = seq
        if reasoning_seq is None:
            reasoning_seq = max(fallback_content_seq - 1, 0) if fallback_content_seq else 0
        await self._record_text_segment_safe(
            context=context,
            parent_call_id=parent_call_id,
            content=content,
            seq=reasoning_seq,
            phase=phase,
            extra_metadata={
                "content_type": "reasoning",
                "show_in_timeline": bool(parent_call_id),
            },
        )
