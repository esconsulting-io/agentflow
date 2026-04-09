# pyright: reportOptionalMemberAccess=false
"""
HistoryRebuilder — reconstructs LLM-compatible conversation history from
persisted conversation_parts.

Extracted from Agent._rebuild_llm_history_from_parts() to improve testability
and readability.  The public interface is the module-level ``rebuild()``
coroutine which Agent delegates to.
"""

import copy
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from framework.database.base import (
    is_execution_request_part_type,
    is_execution_response_part_type,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole
from framework.prompts.context_aggregation import (
    TURN_INPUT_ENRICHMENT_KEY,
    extract_turn_input_content,
)
from framework.services.conversation_service import ConversationService
from framework.utils.serialization import serialize_tool_result

logger = get_logger()

# ---------------------------------------------------------------------------
# History snapshot cache — avoids redundant DB queries + rebuilds when
# conversation history hasn't changed (e.g., during tool-call loops).
# ---------------------------------------------------------------------------

_HISTORY_CACHE_MAX_SIZE = 500
_HISTORY_CACHE_TTL_SEC = 1800  # 30 minutes


@dataclass(slots=True)
class _HistorySnapshot:
    history: list[dict[str, Any]]
    seq_map: list[int | None]
    max_seq: int
    cached_at: float


_history_cache: OrderedDict[str, _HistorySnapshot] = OrderedDict()


def _evict_history_cache() -> None:
    now = time.time()
    expired = [k for k, v in _history_cache.items() if now - v.cached_at > _HISTORY_CACHE_TTL_SEC]
    for k in expired:
        _history_cache.pop(k, None)
    while len(_history_cache) > _HISTORY_CACHE_MAX_SIZE:
        _history_cache.popitem(last=False)


def _compute_max_seq(parts: list[Any]) -> int | None:
    max_val = None
    for p in parts:
        s = p.seq
        if isinstance(s, int) and (max_val is None or s > max_val):
            max_val = s
    return max_val


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def rebuild(
    conversation_id: str,
    parent_call_id: str | None = None,
    include_seq_map: bool = False,
    min_seq: int | None = None,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[int | None]]:
    """Rebuild LLM-compatible conversation history from conversation_parts.

    Fetches parts for the conversation, then filters to the relevant scope.
    For root-level (parent_call_id=None), includes user/agent parts at root
    AND their direct children (tool/sub-agent results).

    If min_seq is provided, only parts with seq > min_seq are loaded —
    used when a memory checkpoint already covers older messages.

    Root-level rebuilds are cached per-conversation so that repeated calls
    within the same agent turn (e.g., tool-call loops) avoid redundant DB
    queries when no new parts have been appended.
    """
    use_cache = parent_call_id is None and min_seq is None

    if use_cache:
        snapshot = _history_cache.get(conversation_id)
        if snapshot is not None and time.time() - snapshot.cached_at < _HISTORY_CACHE_TTL_SEC:
            new_parts = await ConversationService.get_conversation_parts(
                conversation_id,
                limit=None,
                min_seq=snapshot.max_seq,
            )
            if not new_parts:
                if conversation_id in _history_cache:
                    _history_cache.move_to_end(conversation_id)
                if include_seq_map:
                    return copy.deepcopy(snapshot.history), list(snapshot.seq_map)
                return copy.deepcopy(snapshot.history)
        else:
            _history_cache.pop(conversation_id, None)

    # Full rebuild (cache miss, expired, or new parts found)
    all_parts = await ConversationService.get_conversation_parts(
        conversation_id,
        limit=None,
        min_seq=min_seq,
    )
    if not all_parts:
        return ([], []) if include_seq_map else []

    rebuilder = _HistoryRebuilder(conversation_id, parent_call_id, all_parts)
    history, seq_map = rebuilder.run()

    if use_cache and history:
        max_seq_val = _compute_max_seq(all_parts)
        if max_seq_val is not None:
            _history_cache[conversation_id] = _HistorySnapshot(
                history=copy.deepcopy(history),
                seq_map=list(seq_map),
                max_seq=max_seq_val,
                cached_at=time.time(),
            )
            _history_cache.move_to_end(conversation_id)
            _evict_history_cache()

    if include_seq_map:
        return history, seq_map
    return history


# ---------------------------------------------------------------------------
# Internal implementation
# ---------------------------------------------------------------------------


def _max_seq(values: list[int | None]) -> int | None:
    ints = [v for v in values if isinstance(v, int)]
    return max(ints) if ints else None


def _min_seq(values: list[int | None]) -> int | None:
    ints = [v for v in values if isinstance(v, int)]
    return min(ints) if ints else None


def _normalize_role(role: Any) -> str:
    if hasattr(role, "value"):
        role = role.value
    return str(role)


class _HistoryRebuilder:
    """Stateful builder that converts scoped conversation parts into LLM messages."""

    def __init__(self, conversation_id: str, parent_call_id: str | None, all_parts: list[Any]):
        self._conversation_id = conversation_id
        self._parent_call_id = parent_call_id

        self._history: list[dict[str, Any]] = []
        self._seq_map: list[int | None] = []

        # Populated during _scope_parts
        self._scoped_parts: list[Any] = []

        # Populated during _index_request_response_pairs
        self._request_parts_by_call_id: dict[str, Any] = {}
        self._response_parts_by_call_id: dict[str, Any] = {}

        # Pre-process
        self._scope_parts(all_parts)

    # -- Stage 1: scope -------------------------------------------------------

    def _scope_parts(self, all_parts: list[Any]) -> None:
        """Separate root parts and build children index, then scope to the
        requested parent_call_id."""
        root_parts: list[Any] = []
        children_by_parent: dict[str, list[Any]] = {}
        for p in all_parts:
            if p.parent_call_id is None:
                root_parts.append(p)
            else:
                children_by_parent.setdefault(p.parent_call_id, []).append(p)

        if self._parent_call_id is None:
            # Root scope: root parts + direct tool/sub-agent children of root agents
            root_agent_call_ids = {p.call_id for p in root_parts if p.part_type == "agent" and p.call_id}
            scoped = list(root_parts)
            for call_id in root_agent_call_ids:
                for child in children_by_parent.get(call_id, []):
                    if is_execution_request_part_type(child.part_type) or is_execution_response_part_type(
                        child.part_type
                    ):
                        scoped.append(child)
            scoped.sort(key=lambda p: p.seq if p.seq is not None else 0)
        else:
            # Sub-agent scope: only parts under the given parent
            scoped = children_by_parent.get(self._parent_call_id, [])
            scoped.sort(key=lambda p: p.seq if p.seq is not None else 0)

        self._scoped_parts = scoped

    # -- Stage 2: index request/response pairs --------------------------------

    def _index_request_response_pairs(self) -> None:
        """Build request/response lookup dicts and validate uniqueness."""
        conv = self._conversation_id
        parent = self._parent_call_id

        for part in self._scoped_parts:
            call_id = part.call_id
            if not isinstance(call_id, str) or not call_id.strip():
                continue

            if is_execution_request_part_type(part.part_type):
                existing = self._request_parts_by_call_id.get(call_id)
                if existing is not None and existing.part_id != part.part_id:
                    logger.warning(
                        "Duplicate execution request rows for call_id='%s' "
                        "(conversation_id=%s, parent_call_id=%s); keeping latest",
                        call_id,
                        conv,
                        parent,
                    )
                self._request_parts_by_call_id[call_id] = part

            elif is_execution_response_part_type(part.part_type):
                existing = self._response_parts_by_call_id.get(call_id)
                if existing is not None and existing.part_id != part.part_id:
                    logger.warning(
                        "Duplicate execution response rows for call_id='%s' "
                        "(conversation_id=%s, parent_call_id=%s); keeping latest",
                        call_id,
                        conv,
                        parent,
                    )
                self._response_parts_by_call_id[call_id] = part

        orphan_response_ids = [
            cid for cid in self._response_parts_by_call_id if cid not in self._request_parts_by_call_id
        ]
        for cid in orphan_response_ids:
            logger.warning(
                "Skipping orphan execution response '%s' without matching request "
                "(conversation_id=%s, parent_call_id=%s)",
                cid,
                conv,
                parent,
            )
            del self._response_parts_by_call_id[cid]

    # -- Stage 3: build messages -----------------------------------------------

    def _build_messages(self) -> None:
        """Walk scoped_parts sequentially and build the LLM message list."""
        parts = self._scoped_parts
        n = len(parts)
        i = 0

        while i < n:
            part = parts[i]

            if part.part_type == "user":
                self._append_user_message(part)
                i += 1

            elif part.part_type == "system":
                self._append(
                    {"role": MessageRole.SYSTEM, "content": part.content or ""},
                    part.seq if isinstance(part.seq, int) else None,
                )
                i += 1

            elif part.part_type == "system_context":
                # system_context parts are replayed as user-role messages because:
                # 1. Some LLM APIs don't support multiple system messages
                # 2. User-role context is more reliably attended to for injected content
                # 3. The content is not LLM instructions but factual context (e.g., compaction markers)
                self._append(
                    {"role": MessageRole.USER, "content": part.content or ""},
                    part.seq if isinstance(part.seq, int) else None,
                )
                i += 1

            elif part.part_type == "agent":
                agent_texts: list[str] = []
                agent_seqs: list[int | None] = []
                while i < n and parts[i].part_type == "agent":
                    if parts[i].content:
                        agent_texts.append(parts[i].content)
                    agent_seqs.append(parts[i].seq if isinstance(parts[i].seq, int) else None)
                    i += 1

                tool_parts, i = self._collect_tool_request_parts(parts, i, n)
                content = "\n\n".join(agent_texts) if agent_texts else None

                if tool_parts:
                    tool_seqs = [tp.seq if isinstance(tp.seq, int) else None for tp in tool_parts]
                    seq_hint = _max_seq(agent_seqs)
                    if seq_hint is None:
                        seq_hint = _min_seq(tool_seqs)
                    self._append_assistant_tool_turn(tool_parts, content, seq_hint=seq_hint)
                elif content:
                    self._append(
                        {"role": MessageRole.ASSISTANT, "content": content},
                        _max_seq(agent_seqs),
                    )

            elif is_execution_request_part_type(part.part_type):
                tool_parts, i = self._collect_tool_request_parts(parts, i, n)
                tool_seqs = [tp.seq if isinstance(tp.seq, int) else None for tp in tool_parts]
                seq_hint = _min_seq(tool_seqs)
                self._append_assistant_tool_turn(tool_parts, force_empty_content=True, seq_hint=seq_hint)

            elif is_execution_response_part_type(part.part_type):
                i += 1
            else:
                i += 1

    # -- Stage 4: validate integrity -------------------------------------------

    def _validate_integrity(self) -> None:
        """Check tool_call / tool result pairing and repair broken turns in-place.

        Rather than raising on data inconsistencies (which would drop ALL
        history for the conversation), this method logs warnings and strips
        the broken messages so the LLM sees a clean — if incomplete — history.
        """
        conv = self._conversation_id
        parent = self._parent_call_id

        declared_set: set[str] = set()
        seen_results: set[str] = set()
        messages_to_remove: set[int] = set()

        for idx, msg in enumerate(self._history):
            role = _normalize_role(msg.get("role"))
            if role != "assistant":
                continue
            tool_calls = msg.get("tool_calls")
            if not isinstance(tool_calls, list) or not tool_calls:
                continue
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    messages_to_remove.add(idx)
                    break
                tc_id = tc.get("id")
                if not isinstance(tc_id, str) or not tc_id.strip():
                    logger.warning(
                        "Stripping assistant message with tool call missing id (conversation_id=%s, parent_call_id=%s)",
                        conv,
                        parent,
                    )
                    messages_to_remove.add(idx)
                    break
                if tc_id in declared_set:
                    logger.warning(
                        "Stripping assistant message with duplicate tool call id '%s' "
                        "(conversation_id=%s, parent_call_id=%s)",
                        tc_id,
                        conv,
                        parent,
                    )
                    messages_to_remove.add(idx)
                    break
                declared_set.add(tc_id)

        kept_ids: set[str] = set()
        for idx, msg in enumerate(self._history):
            if idx in messages_to_remove or _normalize_role(msg.get("role")) != "assistant":
                continue
            for tc in msg.get("tool_calls") or []:
                tc_id = tc.get("id")
                if isinstance(tc_id, str) and tc_id.strip():
                    kept_ids.add(tc_id)
        for idx in messages_to_remove:
            msg = self._history[idx]
            for tc in msg.get("tool_calls") or []:
                tc_id = tc.get("id")
                if tc_id and tc_id not in kept_ids:
                    declared_set.discard(tc_id)

        for idx, msg in enumerate(self._history):
            role = _normalize_role(msg.get("role"))
            if role != "tool":
                continue
            tc_id = msg.get("tool_call_id")
            if not isinstance(tc_id, str) or not tc_id.strip():
                logger.warning(
                    "Stripping tool message missing tool_call_id (conversation_id=%s, parent_call_id=%s)",
                    conv,
                    parent,
                )
                messages_to_remove.add(idx)
                continue
            if tc_id not in declared_set:
                logger.warning(
                    "Stripping orphan tool result '%s' (conversation_id=%s, parent_call_id=%s)",
                    tc_id,
                    conv,
                    parent,
                )
                messages_to_remove.add(idx)
                continue
            seen_results.add(tc_id)

        missing = declared_set - seen_results
        if missing:
            logger.warning(
                "Tool calls %s missing results — stripping those tool turns (conversation_id=%s, parent_call_id=%s)",
                sorted(missing),
                conv,
                parent,
            )
            all_ids_to_strip: set[str] = set()
            for idx, msg in enumerate(self._history):
                role = _normalize_role(msg.get("role"))
                tcs = msg.get("tool_calls")
                if role == "assistant" and isinstance(tcs, list) and tcs:
                    tc_ids = {tc.get("id") for tc in tcs if isinstance(tc, dict)}
                    if tc_ids & missing:
                        messages_to_remove.add(idx)
                        all_ids_to_strip.update(tc_ids)
            for idx, msg in enumerate(self._history):
                if _normalize_role(msg.get("role")) == "tool" and msg.get("tool_call_id") in all_ids_to_strip:
                    messages_to_remove.add(idx)

        if messages_to_remove:
            self._history = [msg for i, msg in enumerate(self._history) if i not in messages_to_remove]
            self._seq_map = [seq for i, seq in enumerate(self._seq_map) if i not in messages_to_remove]

    # -- Orchestrator ----------------------------------------------------------

    def run(self) -> tuple[list[dict[str, Any]], list[int | None]]:
        """Execute all stages and return (history, seq_map)."""
        if not self._scoped_parts:
            return [], []

        self._index_request_response_pairs()
        self._build_messages()
        self._validate_integrity()
        return self._history, self._seq_map

    # -- Helpers ---------------------------------------------------------------

    def _append(self, message: dict[str, Any], seq: int | None) -> None:
        self._history.append(message)
        self._seq_map.append(seq)

    def _append_user_message(self, part: Any) -> None:
        try:
            enrichment_data = part.enrichment_data if isinstance(part.enrichment_data, dict) else {}
            replay_content = extract_turn_input_content(enrichment_data.get(TURN_INPUT_ENRICHMENT_KEY))
        except (ValueError, TypeError, KeyError):
            logger.warning(
                "Invalid persisted user turn input — falling back to raw content (conversation_id=%s, part_id=%s)",
                self._conversation_id,
                getattr(part, "part_id", "?"),
            )
            replay_content = None
        user_content = replay_content if replay_content is not None else (part.content or "")
        self._append(
            {"role": MessageRole.USER, "content": user_content},
            part.seq if isinstance(part.seq, int) else None,
        )

    @staticmethod
    def _collect_tool_request_parts(parts: list[Any], start: int, n: int) -> tuple[list[Any], int]:
        tool_parts: list[Any] = []
        idx = start
        while idx < n and is_execution_request_part_type(parts[idx].part_type):
            tool_parts.append(parts[idx])
            idx += 1
        return tool_parts, idx

    def _build_tool_calls(self, tool_parts: list[Any]) -> list[dict[str, Any]]:
        tool_calls: list[dict[str, Any]] = []
        for tp in tool_parts:
            tc_id = tp.call_id
            if not isinstance(tc_id, str) or not tc_id.strip():
                logger.warning(
                    "Skipping tool/sub-agent part missing call_id (conversation_id=%s, parent_call_id=%s, part_id=%s)",
                    self._conversation_id,
                    self._parent_call_id,
                    getattr(tp, "part_id", "?"),
                )
                continue
            tool_calls.append(
                {
                    "id": tc_id,
                    "type": "function",
                    "function": {
                        "name": tp.tool_name or "",
                        "arguments": json.dumps(tp.input_data) if tp.input_data else "{}",
                    },
                }
            )
        return tool_calls

    def _response_part_for_request(self, tp: Any) -> Any | None:
        tc_id = tp.call_id
        if not isinstance(tc_id, str) or not tc_id.strip():
            return None
        return self._response_parts_by_call_id.get(tc_id)

    def _build_tool_result(self, tp: Any) -> str:
        response_part = self._response_part_for_request(tp)
        source = response_part or tp

        extra = source.extra_metadata if isinstance(source.extra_metadata, dict) else {}
        cached = extra.get("cached_tool_result")
        if cached is not None:
            return serialize_tool_result(cached, source.tool_name)

        if source.output_data:
            return serialize_tool_result(source.output_data, source.tool_name)
        if source.error_info:
            return json.dumps(source.error_info) if isinstance(source.error_info, dict) else str(source.error_info)
        if tp.status in {"running", "queued", "processing"} and response_part is None:
            return json.dumps({"status": tp.status, "mode": "non_blocking", "tool_call_id": tp.call_id})
        if source.status == "cancelled":
            return json.dumps({"status": "cancelled", "tool_call_id": tp.call_id})
        if source.status == "failed":
            return "Tool call failed"
        return ""

    def _append_tool_results(self, tool_parts: list[Any]) -> None:
        def _result_seq(tp: Any) -> int | None:
            rp = self._response_part_for_request(tp)
            seq_source = rp if rp is not None else tp
            return seq_source.seq if isinstance(seq_source.seq, int) else None

        seq_cache: dict[str, int | None] = {}
        for tp in tool_parts:
            cid = tp.call_id
            if isinstance(cid, str) and cid.strip():
                seq_cache[cid] = _result_seq(tp)

        for tp in sorted(
            tool_parts,
            key=lambda part: (seq_cache.get(part.call_id, 0) or 0, str(part.call_id or "")),
        ):
            tc_id = tp.call_id
            if not isinstance(tc_id, str) or not tc_id.strip():
                continue
            self._append(
                {
                    "role": MessageRole.TOOL,
                    "tool_call_id": tc_id,
                    "name": tp.tool_name,
                    "content": self._build_tool_result(tp) or "No output",
                },
                seq_cache.get(tc_id),
            )

    def _append_assistant_tool_turn(
        self,
        tool_parts: list[Any],
        content: str | None = None,
        *,
        force_empty_content: bool = False,
        seq_hint: int | None = None,
    ) -> None:
        tool_calls = self._build_tool_calls(tool_parts)
        if not tool_calls:
            if content:
                self._append(
                    {"role": MessageRole.ASSISTANT, "content": content},
                    seq_hint,
                )
            return
        msg: dict[str, Any] = {
            "role": MessageRole.ASSISTANT,
            "tool_calls": tool_calls,
        }
        if content:
            msg["content"] = content
        elif force_empty_content:
            msg["content"] = ""
        self._append(msg, seq_hint)
        self._append_tool_results(tool_parts)
