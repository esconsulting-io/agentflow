# pyright: reportOptionalMemberAccess=false, reportArgumentType=false
"""
Conversation Memory Management

Manages conversation history for LLM context optimization while preserving
full conversation_parts for UI rendering and debugging.
"""

import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
import json
from typing import Any

from pydantic import BaseModel, Field

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole, normalize_role
from framework.prompts.system_context import conversation_summary_event, system_event_block
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()


class MemoryConfig(BaseModel):
    """Configuration for conversation memory management."""

    max_conversation_messages: int = 50
    target_conversation_messages: int = 10
    preserve_recent_turns: int = 5
    enable_summarization: bool = True
    summary_max_tokens: int = 10_000
    summary_timeout_seconds: float = 30.0

    @classmethod
    def from_agent(cls, agent: Any) -> "MemoryConfig":
        """Create MemoryConfig from an Agent's configuration."""
        cfg = agent.config
        return cls(
            max_conversation_messages=cfg.max_conversation_messages,
            target_conversation_messages=cfg.target_conversation_messages,
            preserve_recent_turns=cfg.preserve_recent_turns,
            enable_summarization=getattr(cfg, "enable_summarization", True),
            summary_max_tokens=getattr(cfg, "summary_max_tokens", 10_000),
        )


class MemoryCheckpoint(BaseModel):
    """Persisted checkpoint for incremental conversation summarization."""

    summary_text: str = ""
    covered_until_seq: int = 0
    max_conversation_messages: int
    target_conversation_messages: int
    preserve_recent_turns: int
    summary_model: str = DEFAULT_AGENT_LLM_MODEL
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ConversationMemoryManager:
    """
    Conversation memory manager for LLM context optimization.

    Contract:
    - Full conversation remains in conversation_parts for UI/debug.
    - LLM receives compact context: system + summary + recent tail.
    - Summary checkpoint is persisted per conversation for incremental updates.
    """

    MAX_PRIOR_SUMMARY_CHARS = 12_000
    MAX_CHECKPOINT_CAS_RETRIES = 3
    MAX_CONVERSATION_LOCKS = 5_000

    def __init__(
        self,
        config: MemoryConfig | None = None,
        llm_service: Any = None,
    ):
        self.config = config or MemoryConfig()
        self.llm_service = llm_service
        # Per-conversation LRU of asyncio.Locks. Bounded so it cannot grow
        # unbounded under sustained high concurrency. See _get_conversation_lock.
        self._conversation_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()

    def _get_conversation_lock(self, conversation_id: str) -> asyncio.Lock:
        """Get or create a per-conversation lock (LRU-bounded).

        When the lock map is at ``MAX_CONVERSATION_LOCKS``, the oldest entry is
        evicted regardless of held state. In-flight holders still have a strong
        reference to the evicted Lock via their await frame, so their ongoing
        operation completes correctly. The eviction only affects *new* requests
        for that conversation — they get a fresh Lock, which briefly sacrifices
        the serialization invariant for that conversation. Under normal load
        this path is unreachable; under spike load it prevents unbounded memory
        growth at the cost of a short serialization window for cold-evicted
        conversations.
        """
        lock = self._conversation_locks.get(conversation_id)
        if lock is not None:
            self._conversation_locks.move_to_end(conversation_id)
            return lock
        while len(self._conversation_locks) >= self.MAX_CONVERSATION_LOCKS:
            self._conversation_locks.popitem(last=False)
        lock = asyncio.Lock()
        self._conversation_locks[conversation_id] = lock
        return lock

    async def manage_conversation_history(
        self,
        history: list[dict[str, Any]],
        *,
        conversation_id: str | None = None,
        seq_map: list[int | None] | None = None,
        persist_checkpoint: bool = True,
        force_refresh_summary: bool = False,
        allow_background_cold_start: bool = False,
        summarize_even_if_under_limit: bool = False,
        allow_background_checkpoint_refresh: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Prepare LLM-ready history from full conversation history.

        Args:
            history: Full message history.
            conversation_id: Conversation ID for checkpoint load/store.
            seq_map: Per-message DB sequence numbers (same length as history).
                     Required for checkpoint persistence. If None, summarization
                     still works but checkpoints are not read or written.
            persist_checkpoint: Whether to persist checkpoint updates.
            force_refresh_summary: Rebuild summary from scratch.
            allow_background_cold_start: Opt-in flag for the background-first
                summarization path. When True AND we have a persistable
                conversation AND there is no existing checkpoint AND the caller
                did not request a forced rebuild, the manager returns the tail
                with a "being summarized" notice immediately and schedules the
                first summary off the critical path. The next turn will hit
                the checkpoint fast path. Defaults to False so existing call
                sites keep their synchronous semantics.
            summarize_even_if_under_limit: Build or refresh the summary even
                when the raw message count is still under the automatic
                compaction threshold. Useful for explicit user actions such as
                "Summarize Chat History" without forcing a full checkpoint
                rebuild when a reusable checkpoint already exists.
            allow_background_checkpoint_refresh: When an existing checkpoint is
                stale, return it immediately and refresh it off the critical
                path. Disable this for explicit durable compaction jobs that
                must not report completion until the checkpoint is current.
        """
        if not history:
            return history

        if conversation_id and seq_map and persist_checkpoint:
            async with self._get_conversation_lock(conversation_id):
                return await self._manage_history_core(
                    history=history,
                    conversation_id=conversation_id,
                    seq_map=seq_map,
                    persist_checkpoint=True,
                    force_refresh_summary=force_refresh_summary,
                    allow_background_cold_start=allow_background_cold_start,
                    summarize_even_if_under_limit=summarize_even_if_under_limit,
                    allow_background_checkpoint_refresh=allow_background_checkpoint_refresh,
                )

        return await self._manage_history_core(
            history=history,
            conversation_id=conversation_id,
            seq_map=seq_map,
            persist_checkpoint=persist_checkpoint,
            force_refresh_summary=force_refresh_summary,
            allow_background_cold_start=allow_background_cold_start,
            summarize_even_if_under_limit=summarize_even_if_under_limit,
            allow_background_checkpoint_refresh=allow_background_checkpoint_refresh,
        )

    async def _manage_history_core(
        self,
        *,
        history: list[dict[str, Any]],
        conversation_id: str | None,
        seq_map: list[int | None] | None,
        persist_checkpoint: bool,
        force_refresh_summary: bool,
        allow_background_cold_start: bool = False,
        summarize_even_if_under_limit: bool = False,
        allow_background_checkpoint_refresh: bool = True,
    ) -> list[dict[str, Any]]:
        if (
            len(history) <= self.config.max_conversation_messages
            and not force_refresh_summary
            and not summarize_even_if_under_limit
        ):
            return history

        system_msgs: list[dict[str, Any]] = []
        conversation_msgs: list[dict[str, Any]] = []
        conversation_seqs: list[int] = []

        raw_seq_map = seq_map or [None] * len(history)
        last_seq = 0
        for msg, seq in zip(history, raw_seq_map, strict=False):
            if isinstance(seq, int) and seq > last_seq:
                last_seq = seq
            if msg.get("role") in (MessageRole.SYSTEM, "system") or self._is_system_event_message(msg):
                system_msgs.append(msg)
            else:
                conversation_msgs.append(msg)
                if isinstance(seq, int):
                    conversation_seqs.append(seq)
                else:
                    # Missing seq values still need a stable, positive ordering key
                    # so checkpoint coverage can advance incrementally.
                    last_seq += 1
                    conversation_seqs.append(last_seq)

        num_recent = self._calculate_recent_count(conversation_msgs)
        recent_msgs = conversation_msgs[-num_recent:] if num_recent > 0 else []
        target_covered_count = max(0, len(conversation_msgs) - len(recent_msgs))
        if target_covered_count <= 0:
            return system_msgs + recent_msgs

        if not self.config.enable_summarization or not self.llm_service:
            if target_covered_count > 0:
                notice = (
                    f"[Note: {target_covered_count} earlier messages were dropped from context "
                    "because summarization is not available. If you need details from "
                    "earlier in the conversation, use tools to look them up.]"
                )
                recent_msgs = [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs
            return system_msgs + recent_msgs

        old_msgs = conversation_msgs[:target_covered_count]
        target_covered_seq = conversation_seqs[target_covered_count - 1] if conversation_seqs else 0
        can_persist = bool(conversation_id and seq_map and persist_checkpoint)

        existing_checkpoint = await self._load_checkpoint(conversation_id) if can_persist else None

        # Background summarization path: if a stale checkpoint exists, return
        # immediately with the stale summary + recent messages and schedule
        # an async update. Only block when there's NO existing checkpoint.
        if (
            existing_checkpoint
            and self._is_checkpoint_compatible(existing_checkpoint)
            and existing_checkpoint.summary_text.strip()
            and not force_refresh_summary
        ):
            # Check if checkpoint is stale (doesn't cover all old messages)
            covered_count = self._count_messages_covered_by_seq(
                conversation_seqs, existing_checkpoint.covered_until_seq
            )
            checkpoint_is_stale = covered_count < target_covered_count
            if checkpoint_is_stale and allow_background_checkpoint_refresh:
                # Stale but usable — return immediately, update in background
                summary_msg = {
                    "role": MessageRole.USER,
                    "content": conversation_summary_event(existing_checkpoint.summary_text),
                }
                if can_persist:
                    self._schedule_background_summarization(
                        old_msgs=old_msgs,
                        conversation_seqs=conversation_seqs,
                        target_covered_count=target_covered_count,
                        target_covered_seq=target_covered_seq,
                        existing_checkpoint=existing_checkpoint,
                        conversation_id=conversation_id,
                    )
                # Warn the LLM about messages not yet covered by the summary
                gap_start = existing_checkpoint.covered_until_seq
                earliest_recent_seq = (
                    conversation_seqs[target_covered_count] if target_covered_count < len(conversation_seqs) else None
                )
                if earliest_recent_seq is not None and gap_start < earliest_recent_seq:
                    gap_notice = {
                        "role": "system",
                        "content": (
                            "[Note: Some earlier messages in this conversation are being summarized "
                            "and may not be fully reflected in the summary above. If the user references "
                            "something not in your context, let them know you may need to review earlier messages.]"
                        ),
                    }
                    return system_msgs + [summary_msg, gap_notice] + recent_msgs
                return system_msgs + [summary_msg] + recent_msgs
            if not checkpoint_is_stale:
                # Checkpoint is current — use it directly
                summary_msg = {
                    "role": MessageRole.USER,
                    "content": conversation_summary_event(existing_checkpoint.summary_text),
                }
                return system_msgs + [summary_msg] + recent_msgs

            # Stale checkpoint + disabled background refresh is the manual
            # compaction path: keep going so the synchronous summary below
            # covers the requested message range before returning success.

        # Cold-start path: no usable checkpoint, not a forced refresh, caller
        # opted in, and we have a conversation to persist against. Return tail
        # + notice immediately and build the first summary in the background so
        # TTFT stays flat the first time this conversation crosses
        # ``max_conversation_messages``. The next turn will hit the checkpoint
        # fast path. When the caller has not opted in (default), fall through
        # to the synchronous summarization path below.
        if allow_background_cold_start and can_persist and not force_refresh_summary and existing_checkpoint is None:
            self._schedule_background_summarization(
                old_msgs=old_msgs,
                conversation_seqs=conversation_seqs,
                target_covered_count=target_covered_count,
                target_covered_seq=target_covered_seq,
                existing_checkpoint=None,
                conversation_id=conversation_id,
            )
            notice = (
                f"[Note: {len(old_msgs)} earlier messages in this conversation are being "
                "summarized in the background and are not included in this turn's context. "
                "If the user references something from earlier that's not in your view, "
                "let them know you may need to check back in a moment, or use conversation "
                "search tools to look it up. The summary will be available for the next turn.]"
            )
            return system_msgs + [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs

        try:
            summary_text = await self._resolve_summary_text(
                old_msgs=old_msgs,
                conversation_seqs=conversation_seqs,
                target_covered_count=target_covered_count,
                target_covered_seq=target_covered_seq,
                existing_checkpoint=existing_checkpoint,
                force_refresh_summary=force_refresh_summary,
            )
        except (RuntimeError, ValueError, OSError) as e:
            logger.warning(
                "Conversation summarization failed; using recent messages only",
                data={
                    "conversation_id": conversation_id,
                    "old_count": len(old_msgs),
                    "recent_count": len(recent_msgs),
                    "error": str(e),
                },
            )
            notice = (
                f"[Note: {len(old_msgs)} earlier messages could not be summarized and were "
                "dropped from context. If you need details from earlier in the conversation, "
                "use tools to look them up rather than relying on memory.]"
            )
            return system_msgs + [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs

        if not summary_text.strip():
            return system_msgs + recent_msgs

        summary_msg = {
            "role": MessageRole.USER,
            "content": conversation_summary_event(summary_text),
        }
        pruned_history = system_msgs + [summary_msg] + recent_msgs

        if can_persist:
            checkpoint = self._build_checkpoint(
                summary_text=summary_text,
                covered_until_seq=target_covered_seq,
            )
            await self._persist_checkpoint(
                conversation_id=conversation_id,
                checkpoint=checkpoint,
                previous=existing_checkpoint,
            )

        return pruned_history

    def _schedule_background_summarization(
        self,
        *,
        old_msgs: list[dict[str, Any]],
        conversation_seqs: list[int],
        target_covered_count: int,
        target_covered_seq: int,
        existing_checkpoint: MemoryCheckpoint | None,
        conversation_id: str,
    ) -> None:
        """Fire-and-forget background task to build or refresh a summary checkpoint.

        Handles both paths:
        - ``existing_checkpoint`` given → incremental update over the delta.
        - ``existing_checkpoint`` None → fresh full summary (cold start). This
          runs off the critical path so TTFT stays flat the first time a
          conversation crosses ``max_conversation_messages``.
        """

        async def _background_summarize():
            try:
                summary_text = await self._resolve_summary_text(
                    old_msgs=old_msgs,
                    conversation_seqs=conversation_seqs,
                    target_covered_count=target_covered_count,
                    target_covered_seq=target_covered_seq,
                    existing_checkpoint=existing_checkpoint,
                    force_refresh_summary=False,
                )
                if summary_text.strip():
                    checkpoint = self._build_checkpoint(
                        summary_text=summary_text,
                        covered_until_seq=target_covered_seq,
                    )
                    await self._persist_checkpoint(
                        conversation_id=conversation_id,
                        checkpoint=checkpoint,
                        previous=existing_checkpoint,
                    )
                    logger.info(
                        "Background summarization completed",
                        data={"conversation_id": conversation_id},
                    )
            except (RuntimeError, ValueError, OSError) as e:
                logger.warning(
                    "Background summarization failed",
                    data={"conversation_id": conversation_id, "error": str(e)},
                )

        fire_and_forget(_background_summarize(), description="background conversation summarization")

    async def _resolve_summary_text(
        self,
        *,
        old_msgs: list[dict[str, Any]],
        conversation_seqs: list[int],
        target_covered_count: int,
        target_covered_seq: int,
        existing_checkpoint: MemoryCheckpoint | None,
        force_refresh_summary: bool,
    ) -> str:
        if force_refresh_summary or not existing_checkpoint:
            logger.info(f"Building fresh conversation summary over {len(old_msgs)} messages")
            return await self._summarize_messages(old_msgs)

        if not self._is_checkpoint_compatible(existing_checkpoint):
            logger.info(
                "Checkpoint incompatible (config/prompt mismatch); rebuilding summary",
                data={"message_count": len(old_msgs)},
            )
            return await self._summarize_messages(old_msgs)

        if existing_checkpoint.covered_until_seq < 0:
            logger.warning(
                "Checkpoint covered_until_seq out of range; rebuilding summary",
                data={"covered_until_seq": existing_checkpoint.covered_until_seq},
            )
            return await self._summarize_messages(old_msgs)

        covered_count = self._count_messages_covered_by_seq(conversation_seqs, existing_checkpoint.covered_until_seq)
        if covered_count > target_covered_count:
            logger.info(
                "Checkpoint coverage exceeds target; rebuilding summary",
                data={"covered_count": covered_count, "target_covered_count": target_covered_count},
            )
            return await self._summarize_messages(old_msgs)

        base_summary = existing_checkpoint.summary_text
        if len(base_summary) > self.MAX_PRIOR_SUMMARY_CHARS:
            logger.info(f"Compacting oversized summary (chars={len(base_summary)})")
            base_summary = await self._compact_summary_text(base_summary)

        if covered_count == target_covered_count:
            return base_summary

        delta_msgs = old_msgs[covered_count:]
        if not delta_msgs:
            return base_summary

        logger.info(
            "Updating summary incrementally",
            data={
                "covered_seq": existing_checkpoint.covered_until_seq,
                "target_seq": target_covered_seq,
                "delta_count": len(delta_msgs),
            },
        )
        return await self._summarize_messages(delta_msgs, prior_summary=base_summary)

    def _is_checkpoint_compatible(self, checkpoint: MemoryCheckpoint) -> bool:
        return (
            checkpoint.max_conversation_messages == self.config.max_conversation_messages
            and checkpoint.target_conversation_messages == self.config.target_conversation_messages
            and checkpoint.preserve_recent_turns == self.config.preserve_recent_turns
        )

    def _build_checkpoint(self, *, summary_text: str, covered_until_seq: int) -> MemoryCheckpoint:
        return MemoryCheckpoint(
            summary_text=summary_text.strip(),
            covered_until_seq=covered_until_seq,
            max_conversation_messages=self.config.max_conversation_messages,
            target_conversation_messages=self.config.target_conversation_messages,
            preserve_recent_turns=self.config.preserve_recent_turns,
            summary_model=DEFAULT_AGENT_LLM_MODEL,
        )

    async def _load_checkpoint(self, conversation_id: str | None) -> MemoryCheckpoint | None:
        if not conversation_id:
            return None
        try:
            from framework.services.conversation_service import ConversationService

            raw = await ConversationService.get_memory_checkpoint(conversation_id)
            if not isinstance(raw, dict):
                return None
            return MemoryCheckpoint.model_validate(raw)
        except (RuntimeError, ValueError, OSError) as e:
            logger.warning(
                "Failed to load memory checkpoint",
                data={"conversation_id": conversation_id, "error": str(e)},
            )
            return None

    async def _persist_checkpoint(
        self,
        *,
        conversation_id: str,
        checkpoint: MemoryCheckpoint,
        previous: MemoryCheckpoint | None,
    ) -> None:
        if previous and (
            previous.covered_until_seq == checkpoint.covered_until_seq
            and previous.summary_text == checkpoint.summary_text
            and self._is_checkpoint_compatible(previous)
        ):
            return
        try:
            from framework.services.conversation_service import ConversationService

            prior_covered_seq = previous.covered_until_seq if previous else -1
            expected_updated_at = previous.updated_at if previous else None
            for _attempt in range(self.MAX_CHECKPOINT_CAS_RETRIES):
                updated = await ConversationService.compare_and_set_memory_checkpoint(
                    conversation_id=conversation_id,
                    checkpoint=checkpoint.model_dump(),
                    expected_updated_at=expected_updated_at,
                )
                if updated:
                    if checkpoint.covered_until_seq > prior_covered_seq:
                        await self._write_compaction_context(
                            conversation_id,
                            checkpoint.covered_until_seq,
                        )
                    return

                latest = await self._load_checkpoint(conversation_id)
                if latest and latest.covered_until_seq >= checkpoint.covered_until_seq:
                    return
                expected_updated_at = latest.updated_at if latest else None

            logger.warning(
                "Failed to persist memory checkpoint after retries",
                data={"conversation_id": conversation_id},
            )
        except (RuntimeError, ValueError, OSError) as e:
            logger.warning(
                "Failed to persist memory checkpoint",
                data={"conversation_id": conversation_id, "error": str(e)},
            )

    @staticmethod
    async def _write_compaction_context(conversation_id: str, covered_until_seq: int) -> None:
        try:
            from framework.services.conversation_service import ConversationService

            await ConversationService.add_system_event_part(
                conversation_id=conversation_id,
                content=system_event_block(
                    "history_compacted",
                    "The conversation above this point was summarized to manage context "
                    "length. If you need specific details from the earlier conversation "
                    "that the summary does not cover, "
                    "use the search_past_conversations tool.",
                ),
                part_id=f"ctx_compaction_{conversation_id}_{covered_until_seq}",
                extra_metadata={
                    "trigger_type": "history_compaction",
                    "trigger_display": "History summarized",
                    "covered_until_seq": covered_until_seq,
                    "summary_storage": "conversation.metadata.llm_memory_checkpoint.summary_text",
                    "show_in_timeline": False,
                },
            )
        except (RuntimeError, ValueError, OSError) as e:
            logger.warning(
                "Failed to write compaction context",
                data={"conversation_id": conversation_id, "error": str(e)},
            )

    @staticmethod
    def _is_system_event_message(message: dict[str, Any]) -> bool:
        # Durable system-event parts replay as user-role messages for provider
        # compatibility, but they must not count as actual user turns for
        # pruning or summarization.
        content = message.get("content")
        return isinstance(content, str) and "<system_events>" in content and "</system_events>" in content

    @staticmethod
    def _count_messages_covered_by_seq(seqs: list[int], covered_until_seq: int) -> int:
        if covered_until_seq < 0:
            return 0
        return sum(1 for seq in seqs if seq <= covered_until_seq)

    def _calculate_recent_count(self, messages: list[dict[str, Any]]) -> int:
        if not messages:
            return 0

        turn_count = 0
        msg_count = 0
        for msg in reversed(messages):
            role = msg.get("role")
            if role in (MessageRole.USER, "user"):
                turn_count += 1
                if turn_count > self.config.preserve_recent_turns:
                    break
            msg_count += 1
        count = max(msg_count, self.config.target_conversation_messages)

        # Never split inside an assistant+tool turn. Loop until the boundary
        # is clean: no tool at the start of recent, no assistant-with-tool_calls
        # at the end of old.
        split = len(messages) - count
        while 0 < split < len(messages):
            role = normalize_role(messages[split].get("role"))
            if role == "tool":
                count += 1
                split -= 1
                continue
            if split > 0:
                prev_role = normalize_role(messages[split - 1].get("role"))
                if prev_role == "assistant" and messages[split - 1].get("tool_calls"):
                    count += 1
                    split -= 1
                    continue
            break

        return min(count, len(messages))

    async def _summarize_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        prior_summary: str | None = None,
    ) -> str:
        formatted = self._format_messages(messages)
        conversation_text = "\n".join(formatted)

        prompt = self._build_summary_prompt(
            conversation_text=conversation_text,
            prior_summary=prior_summary,
        )

        response = await asyncio.wait_for(
            self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.0,
                stream=False,
                max_tokens=self.config.summary_max_tokens,
                # Pin reasoning_effort explicitly so a future change to
                # DEFAULT_CHAT_REASONING_EFFORT can't silently raise the
                # summary latency budget. Summarization is background
                # work — fastest reasoning wins.
                reasoning_effort="low",
                model_use_case="conversation_summary",
            ),
            timeout=self.config.summary_timeout_seconds,
        )
        return self._extract_summary_text(response)

    async def _compact_summary_text(self, summary_text: str) -> str:
        prompt = f"""Condense this running conversation summary while preserving key facts:
- The user's original request and any constraints they stated
- Decisions made and why
- Tool call outcomes and how they informed next steps
- What was accomplished and what remains unresolved

Keep it concise and faithful. Do not add new information.

Summary to condense:
{summary_text}

Condensed summary:"""

        response = await asyncio.wait_for(
            self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.0,
                stream=False,
                max_tokens=min(self.config.summary_max_tokens, 2_000),
                # See _build_summary: pin minimal reasoning for the
                # background compaction path for the same reason.
                reasoning_effort="low",
                model_use_case="conversation_summary",
            ),
            timeout=self.config.summary_timeout_seconds,
        )
        compacted = self._extract_summary_text(response)
        return compacted if compacted.strip() else summary_text

    def _build_summary_prompt(self, *, conversation_text: str, prior_summary: str | None) -> str:
        if prior_summary and prior_summary.strip():
            return f"""You maintain a running summary of a conversation between a user and an AI assistant.

Existing summary:
{prior_summary.strip()}

New conversation messages:
{conversation_text}

Rewrite the full summary so it includes both the existing context and the new messages.
Focus on information that would be helpful for continuing the conversation:
- The user's original request and any constraints they stated
- Decisions made and why (what options were considered, what was chosen)
- Tool call outcomes: what was searched/retrieved, what the results were, and how they informed next steps
- What was accomplished and what remains unresolved
Keep it concise and factual. Do not add information not present in the messages.

Updated summary:"""

        return f"""Summarize this conversation between a user and an AI assistant.
Focus on information that would be helpful for continuing the conversation:
- The user's original request and any constraints they stated
- Decisions made and why (what options were considered, what was chosen)
- Tool call outcomes: what was searched/retrieved, what the results were, and how they informed next steps
- What was accomplished and what remains unresolved
Keep it concise and factual. Do not include speculation.

Conversation messages:
{conversation_text}

Summary:"""

    def _format_messages(self, messages: list[dict[str, Any]]) -> list[str]:
        formatted: list[str] = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content_text = self._normalize_content(msg.get("content", ""))
            if role in (MessageRole.USER, "user"):
                if content_text:
                    formatted.append(f"User: {content_text}")
                continue

            if role in (MessageRole.ASSISTANT, "assistant"):
                tool_calls = msg.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    names = []
                    for tc in tool_calls:
                        if isinstance(tc, dict):
                            func = tc.get("function") or {}
                            name = func.get("name") if isinstance(func, dict) else None
                            if isinstance(name, str) and name:
                                names.append(name)
                    if names:
                        formatted.append(f"Assistant tool calls: {', '.join(names)}")
                if content_text:
                    formatted.append(f"Assistant: {content_text}")
                continue

            if role in (MessageRole.TOOL, "tool"):
                if content_text:
                    formatted.append(f"Tool result: {content_text}")
                continue

            if content_text:
                formatted.append(f"{role}: {content_text}")
        return formatted

    @staticmethod
    def _normalize_content(content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if content is None:
            return ""
        try:
            return json.dumps(content)
        except (TypeError, ValueError):
            return str(content).strip()

    @staticmethod
    def _extract_summary_text(response: Any) -> str:
        if not hasattr(response, "choices") or not response.choices:
            raise ValueError("Invalid LLM response format")
        message = getattr(response.choices[0], "message", None)
        content = getattr(message, "content", "")
        return content.strip() if isinstance(content, str) else str(content).strip()
