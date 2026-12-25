# pyright: reportOptionalMemberAccess=false, reportArgumentType=false
"""
Conversation Memory Management

Manages conversation history for LLM context optimization while preserving
full conversation_parts for UI rendering and debugging.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
import contextlib
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import threading
from typing import Any
from weakref import WeakValueDictionary

from sqlalchemy import text

from agentflow_core.agents import checkpoint_source
from agentflow_core.agents.memory_checkpoint import (
    MemoryCheckpoint,
    MemoryCheckpointFingerprint,
    NativeCompactionProvenance,
    NativeCompactionRecord,
    SummarizedImage,
    SummaryReference,
    SummaryRequest,
    compaction_request_digest,
    conversation_summary_message,
)
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.batch.child_notice_receipts import pinned_receipt_seqs
from agentflow_core.citations.egress import expand_citation_arguments, expand_owned_citation_messages
from agentflow_core.context.child_notice import CHILD_NOTICE_RESULT_KEY, render_child_notice_message
from agentflow_core.context.message_roles import INJECTED_CONTINUATION_KEY, MessageRole, normalize_role
from agentflow_core.context.prompt_text import sanitize_assistant_artifacts
from agentflow_core.context.system_context import escape_context_body, is_system_event_message
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import write_system_event
from agentflow_core.database import response_write_fences
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.outbox_contract import WriterIntentTarget
from agentflow_core.file_inputs.attachment_images import (
    content_image_refs,
    image_placeholder_text,
)
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import (
    ReasoningReplayScope,
    background_reasoning_for_model,
)
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.message_tokens import (
    _count_message_tokens,
    _encrypted_reasoning_billed_tokens,
    _message_for_token_count,
)
from agentflow_core.model_requests.message_seq import message_seq, strip_seq_keys
from agentflow_core.models.system_events import SystemEventKind
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tool_results.result_bounding import fit_tool_messages_to_model

logger = get_logger()

# Persisted system events carry the same canonical send-time envelope as user turns.
_COMPACTION_MARKER_RE = re.compile(
    r'\A(?:<turn_context>\n<event_at utc="[^"\n]+"/>\n</turn_context>\n\n)?'
    r"<system_events>\s*<(?P<tag>history_compacted|history_compacted_visible)>.*</(?P=tag)>\s*</system_events>\Z",
    re.DOTALL,
)

# ``(model, digest-of-counted-form)``. See ``_token_count_memo_key``.
TokenCountMemoKey = tuple[str, str]
# ``(kind, model, digest-of-payload)``. See ``_envelope_token_count``.
EnvelopeTokenMemoKey = tuple[str, str, str]


class HistoryBudgetExceeded(RuntimeError):
    """History that compaction must keep or summarize does not fit its token budget.

    Raised when pinned unconsumed receipts cannot fit beside the request prefix
    and the handoff, or when a summarizer prompt (one turn, or the fixed part of
    a chunk) exceeds the summary prompt budget. ``message_tokens`` is the
    measured size and ``budget_tokens`` the budget it exceeds. Callers surface it
    as a terminal user-facing error so the user can ask for a smaller query,
    paginate, or use a model with a larger context window.
    """

    def __init__(self, *, message_tokens: int, budget_tokens: int, model: str):
        self.message_tokens = message_tokens
        self.budget_tokens = budget_tokens
        self.model = model
        if message_tokens > 0:
            msg = (
                f"Last tool result is {message_tokens} tokens, exceeds the model's "
                f"per-message budget of {budget_tokens} tokens. Try a smaller query, "
                f"add a row limit, or use a model with a larger context window."
            )
        else:
            msg = (
                "Tail collapsed to empty after token-budget shrink — likely orphaned "
                "tool messages. Try a smaller query or use a model with a larger "
                "context window."
            )
        super().__init__(msg)


class _ContextPolicyError(HistoryBudgetExceeded):
    def __init__(
        self,
        *,
        context_tokens: int,
        output_reserve_tokens: int,
        policy_limit_tokens: int,
        model: str,
        message: str,
    ):
        self.context_tokens = context_tokens
        self.output_reserve_tokens = output_reserve_tokens
        self.policy_limit_tokens = policy_limit_tokens
        self.budget_tokens = policy_limit_tokens - output_reserve_tokens
        self.model = model
        self.message_tokens = context_tokens
        RuntimeError.__init__(self, message)


class OutboundContextBudgetExceeded(_ContextPolicyError):
    """The fully assembled provider request exceeds the compaction policy."""

    def __init__(
        self,
        *,
        context_tokens: int,
        output_reserve_tokens: int,
        policy_limit_tokens: int,
        context_window_tokens: int,
        model: str,
    ):
        self.context_window_tokens = context_window_tokens
        super().__init__(
            context_tokens=context_tokens,
            output_reserve_tokens=output_reserve_tokens,
            policy_limit_tokens=policy_limit_tokens,
            model=model,
            message=(
                f"Assembled LLM request ({context_tokens:,} input + {output_reserve_tokens:,} reserved output tokens) "
                f"exceeds the {policy_limit_tokens:,}-token compaction limit within the "
                f"{context_window_tokens:,}-token window for model {model!r}. "
                "Shorten the conversation or use a model with a larger context window."
            ),
        )


async def count_message_tokens(messages: list[dict[str, Any]], model: str) -> int:
    """Async wrapper for :func:`_count_message_tokens`.

    tiktoken encoding of a long message list takes 50-200ms of pure CPU; run
    it off the event loop so concurrent chats are not stalled.
    """
    return await asyncio.to_thread(_count_message_tokens, messages, model)


def _token_count_memo_key(
    message: dict[str, Any], model: str, replay_scope: ReasoningReplayScope | None
) -> TokenCountMemoKey:
    """Key a per-message token count by model and the digest of its COUNTED form.

    The digest covers ``_message_for_token_count(message, replay_scope)`` — the exact
    dict handed to the tokenizer — not the raw message. Two consequences make
    this the right key:

    - Provider-specific reasoning rendering is folded in, so an Anthropic
      thinking turn and the same turn priced for another provider cannot share
      an entry even though the raw dicts match.
    - Any change to what gets counted (decay, an eviction stub replacing a tool
      result, an edited turn) yields a different digest and naturally recounts,
      with no invalidation bookkeeping to keep in sync.

    Every message shape memoizes. The superseded key-set allowlist admitted
    only ``{role, content, _seq}`` messages, so tool results
    (``tool_call_id``/``name``) and assistant tool-call turns (``tool_calls``,
    ``thinking_blocks``, ``reasoning_content``) — the bulk of an agentic
    history's bytes — re-tokenized on every single call.

    ``_seq`` is not a separate key component: when present it is part of the
    counted dict and therefore already inside the digest, and when absent
    (fresh user turns, synthesized summaries) content alone still memoizes.
    """
    return (
        model,
        canonical_json_hash(
            [
                _message_for_token_count(message, replay_scope),
                _encrypted_reasoning_billed_tokens(message, replay_scope),
            ],
            coerce_unserializable=True,
        ),
    )


def _per_message_token_counts(
    messages: list[dict[str, Any]],
    model: str,
    memo: "OrderedDict[TokenCountMemoKey, int]",
    memo_max_entries: int,
    memo_lock: "threading.Lock",
    replay_scope: ReasoningReplayScope | None,
) -> list[int]:
    """Tokenize each message once, reusing prior counts via a stable memo key.

    Authoritative concurrency/safety contract for the token-count memo (the
    other touch points — the ``_token_count_memo`` / ``_token_memo_lock``
    fields — point here):

    - Runs the whole loop synchronously in one shot; callers offload it via a
      single ``asyncio.to_thread`` hop so a long history is not tokenized N
      times on the event loop.
    - EVERY message memoizes, keyed by the digest of its counted form (see
      ``_token_count_memo_key``). Rebuilt history dicts are fresh objects every
      turn but hash identically, so a long agentic tail — tool results and
      assistant tool-call turns included — is tokenized once per distinct
      content, not once per call.
    - Only ``digest -> int`` is retained. No message payload is held by the
      memo, so a large in-flight tool result costs 96 bytes of key, not its
      bytes.
    - The memo is shared across the manager instance and this runs on
      ``asyncio.to_thread`` worker threads; the sub-agent history path does
      not serialize on the per-conversation ``asyncio.Lock``, so concurrent
      delegations can run this on two worker threads against the same
      ``OrderedDict``. ``memo_lock`` is a ``threading.Lock`` (not
      ``asyncio.Lock`` — the critical section runs on threadpool threads, not
      the event loop) and guards only the memo read/reorder/evict/insert
      bookkeeping; the tiktoken computation stays outside the lock so
      concurrent tokenization is not serialized.
    """
    counts: list[int] = []
    for msg in messages:
        key = _token_count_memo_key(msg, model, replay_scope)
        with memo_lock:
            cached = memo.get(key)
            if cached is not None:
                memo.move_to_end(key)
                counts.append(cached)
                continue
        tokens = _count_message_tokens([msg], model, replay_scope)
        counts.append(tokens)
        with memo_lock:
            while len(memo) >= memo_max_entries:
                memo.popitem(last=False)
            memo[key] = tokens
    return counts


# Bump when the summarization prompt changes in a way that makes existing
# summaries no longer represent what the current prompt would produce — which
# includes a change to the persisted checkpoint shape, since that is what a
# stored summary means. A checkpoint from another version still windows history
# and is sent as written; the next compaction folds it in as the previous handoff.
SUMMARY_PROMPT_VERSION = "conversation-handoff-v3"

# Newest references a handoff keeps; older ones remain in conversation_parts.
MAX_SUMMARY_REFERENCES = 200

_ARTIFACT_OR_CACHE_ID_RE = re.compile(r"\b(?:art|cr)_[0-9a-f]{12}\b")
_ATTACHMENT_REF_RE = re.compile(r'<attached_document\b(?=[^>]*\bid="(?P<id>[^"]+)")(?=[^>]*\bfile="(?P<file>[^"]+)")')


def summarized_images_after(
    previous: MemoryCheckpoint | None, summarized_messages: Sequence[Mapping[str, Any]]
) -> list[SummarizedImage]:
    """The images a new checkpoint covers: its predecessor's plus those in the newly summarized messages."""
    images: dict[str, SummarizedImage] = {
        image.file_id: image for image in (previous.summarized_images if previous is not None else [])
    }
    for message in summarized_messages:
        for ref in content_image_refs(message.get("content")):
            images.setdefault(ref.file_id, SummarizedImage(file_id=ref.file_id, filename=ref.filename))
    return list(images.values())


def summary_references_after(
    previous: MemoryCheckpoint | None, summarized_messages: Sequence[Mapping[str, Any]]
) -> list[SummaryReference]:
    """The ids a new checkpoint carries: its predecessor's plus those in the newly summarized messages.

    Tool-call ids name results ``get_cached_result`` pages back; artifact,
    cached-result and attachment ids are read from message text and tool-call
    arguments. The newest ``MAX_SUMMARY_REFERENCES`` are kept, oldest first.
    """
    references: dict[str, SummaryReference] = {
        reference.id: reference for reference in (previous.references if previous is not None else [])
    }

    def add(reference: SummaryReference) -> None:
        references.pop(reference.id, None)
        references[reference.id] = reference

    def add_text_ids(text: str) -> None:
        for match in _ARTIFACT_OR_CACHE_ID_RE.finditer(text):
            found = match.group(0)
            if found.startswith("art_"):
                add(SummaryReference(id=found, kind="artifact", label="artifact"))
            else:
                add(SummaryReference(id=found, kind="cached_result", label="cached tool result"))
        for match in _ATTACHMENT_REF_RE.finditer(text):
            add(SummaryReference(id=match.group("id"), kind="attachment", label=f"attachment {match.group('file')}"))

    for message in summarized_messages:
        content = message.get("content")
        add_text_ids(content if isinstance(content, str) else json.dumps(content, default=str))
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, Mapping):
                continue
            function = tool_call.get("function")
            name = function.get("name") if isinstance(function, Mapping) else None
            call_id = tool_call.get("id")
            if isinstance(call_id, str) and call_id and isinstance(name, str) and name:
                add(SummaryReference(id=call_id, kind="tool_call", label=f"{name} call"))
            arguments = function.get("arguments") if isinstance(function, Mapping) else None
            if isinstance(arguments, str):
                add_text_ids(arguments)
    return list(references.values())[-MAX_SUMMARY_REFERENCES:]


def build_memory_checkpoint_fingerprint(*, keep_messages: int, summary_model: str) -> MemoryCheckpointFingerprint:
    """Build the canonical identity for a local summary checkpoint written by ``summary_model``."""
    return MemoryCheckpointFingerprint(
        summary_model=summary_model,
        prompt_version=SUMMARY_PROMPT_VERSION,
        retention_policy=f"recent_user_messages:{keep_messages}",
    )


def checkpoint_extends_incrementally(checkpoint: MemoryCheckpoint, *, keep_messages: int, summary_model: str) -> bool:
    """Return whether the next handoff may extend ``checkpoint`` with only the new messages.

    Only a checkpoint written by the same model, prompt and retention policy is
    extended. Any other checkpoint is still read and sent as written; the next
    compaction rewrites it from its rendered summary message.
    """
    fingerprint = checkpoint.fingerprint
    return fingerprint is not None and fingerprint == build_memory_checkpoint_fingerprint(
        keep_messages=keep_messages, summary_model=summary_model
    )


class ConversationMemoryManager:
    """
    Conversation memory manager for LLM context optimization.

    Contract:
    - Full conversation remains in conversation_parts for UI/debug.
    - A compacted request is system + one handoff message + the current turn.
    - Summary checkpoint is persisted per conversation for incremental updates.
    """

    MAX_CHECKPOINT_CAS_RETRIES = 3
    MAX_TOKEN_MEMO_ENTRIES = 4_096
    # Envelope entries are one per model (the template base charge) plus one
    # per distinct tool schema array per model. A handful in practice.
    MAX_ENVELOPE_MEMO_ENTRIES = 64

    def __init__(
        self,
        config: MemoryConfig | None = None,
        llm_service: Any = None,
    ):
        self.config = config or MemoryConfig()
        self.llm_service = llm_service
        # Live operations retain their lock; idle conversations disappear.
        self._conversation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # LRU memo of per-message token counts, keyed by model and the digest
        # of the message's counted form.
        # Concurrency contract: see ``_per_message_token_counts``.
        self._token_count_memo: OrderedDict[TokenCountMemoKey, int] = OrderedDict()
        # Guards ``_token_count_memo`` bookkeeping.
        # Concurrency contract: see ``_per_message_token_counts``.
        self._token_memo_lock = threading.Lock()
        # LRU memo of the non-message parts of an outbound request: the
        # per-call chat-template base charge and the tools-schema delta.
        # See ``_envelope_token_count``.
        self._envelope_token_memo: OrderedDict[EnvelopeTokenMemoKey, int] = OrderedDict()
        self._envelope_memo_lock = threading.Lock()

    def _envelope_token_count(self, kind: str, model: str, digest: str, compute: Callable[[], int]) -> int:
        """Memoize a non-message component of an outbound request.

        Both components are pure functions of ``(model, payload)`` that the
        guard recomputed on every stream open: the chat-template base charge
        (payload-free) and the tools-schema delta (~1.2ms for a 25-tool array).
        Keyed by content digest rather than ``id(tools)`` — the tools list is
        rebuilt per turn, so identity would never hit.
        """
        key: EnvelopeTokenMemoKey = (kind, model, digest)
        with self._envelope_memo_lock:
            cached = self._envelope_token_memo.get(key)
            if cached is not None:
                self._envelope_token_memo.move_to_end(key)
                return cached
        value = compute()
        with self._envelope_memo_lock:
            while len(self._envelope_token_memo) >= self.MAX_ENVELOPE_MEMO_ENTRIES:
                self._envelope_token_memo.popitem(last=False)
            self._envelope_token_memo[key] = value
        return value

    def _base_template_tokens(self, model: str) -> int:
        """The per-call chat-template charge LiteLLM adds to any message list."""
        return self._envelope_token_count("base", model, "", lambda: _count_message_tokens([], model))

    def _tools_schema_delta_tokens(self, tools: list[dict[str, Any]] | None, model: str) -> int:
        """Tokens the tool schemas add on top of a message-free request."""
        if not tools:
            return 0
        return self._envelope_token_count(
            "tools",
            model,
            canonical_json_hash(tools, coerce_unserializable=True),
            lambda: count_local_tokens(model=model, messages=[], tools=tools) - self._base_template_tokens(model),
        )

    def _history_tokens(
        self, messages: list[dict[str, Any]], model: str, replay_scope: ReasoningReplayScope | None = None
    ) -> int:
        """Bulk-equivalent history count, served from the per-message memo.

        Every one-message count carries the chat-template base charge, so a
        naive sum charges it N times. Subtracting ``base * (n - 1)`` reproduces
        LiteLLM's own single-call total exactly — verified bit-identical across
        Anthropic, OpenAI, and DeepSeek routes at n = 1/2/5/10/25 — so a count
        served from the memo and a count taken fresh drive the same compaction
        decision.
        """
        base = self._base_template_tokens(model)
        if not messages:
            return base
        counts = _per_message_token_counts(
            messages,
            model,
            self._token_count_memo,
            self.MAX_TOKEN_MEMO_ENTRIES,
            self._token_memo_lock,
            replay_scope,
        )
        return sum(counts) - base * (len(messages) - 1)

    async def fit_tool_messages_to_model(
        self, messages: list[dict[str, Any]], *, model: str, max_result_tokens: int | None = None
    ) -> list[dict[str, Any]]:
        """Fit in one worker hop, warming the same memo used by the final outbound guard."""

        if not any(
            (message.get("role") == "tool" and isinstance(message.get("content"), str))
            or CHILD_NOTICE_RESULT_KEY in message
            for message in messages
        ):
            return messages
        return await asyncio.to_thread(
            fit_tool_messages_to_model,
            messages,
            model=model,
            count_tokens=lambda message: self._history_tokens([message], model),
            max_result_tokens=max_result_tokens,
        )

    async def count_history_tokens(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        replay_scope: ReasoningReplayScope | None = None,
    ) -> int:
        """Count ``messages`` as LiteLLM would in one call, reusing the memo.

        Drop-in for ``count_message_tokens`` on the manager's hot paths (the
        turn-start system-prefix measurement, the final pre-dispatch guard).
        One thread hop for the whole list.
        """
        if replay_scope is not None and replay_scope.model != model:
            raise ValueError(f"Replay scope for {replay_scope.model!r} cannot price a request to {model!r}")
        return await asyncio.to_thread(self._history_tokens, messages, model, replay_scope)

    async def count_sent_history_tokens(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        replay_scope: ReasoningReplayScope | None = None,
    ) -> int:
        """Count ``messages`` as ``model`` receives them, after fitting each tool result to its budget."""
        return await self.count_history_tokens(
            await self.fit_tool_messages_to_model(messages, model=model), model=model, replay_scope=replay_scope
        )

    async def count_outbound_context_tokens(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        model: str,
        replay_scope: ReasoningReplayScope | None,
    ) -> int:
        """Count assembled provider input while reusing stable message counts.

        ``replay_scope`` is the request's model, provider account and tool set
        (``reasoning_replay_scope``); reasoning artifacts the dispatch fence
        withholds from that request are not counted.
        """
        message_tokens, tools_delta = await asyncio.gather(
            self.count_history_tokens(messages, model=model, replay_scope=replay_scope),
            asyncio.to_thread(self._tools_schema_delta_tokens, tools, model),
        )
        return message_tokens + tools_delta

    @staticmethod
    def _trace_capture(
        trace_recorder: Any | None,
        name: str,
        label: str,
        *,
        result: dict[str, Any] | None = None,
        parent_call_id: str | None = None,
    ) -> Any:
        if trace_recorder is None:
            return contextlib.nullcontext()
        return trace_recorder.capture(name, label, result=result, parent_call_id=parent_call_id)

    def _get_conversation_lock(self, conversation_id: str) -> asyncio.Lock:
        """Get the live lock for a conversation without retaining idle locks."""
        lock = self._conversation_locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._conversation_locks[conversation_id] = lock
        return lock

    async def compact_history(
        self,
        history: list[dict[str, Any]],
        *,
        request: SummaryRequest,
        trigger_reason: str,
        conversation_id: str | None = None,
        persist_checkpoint: bool = True,
        checkpoint_scope_key: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        trace_recorder: Any | None = None,
        trace_parent_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fold everything before the current user turn into one handoff message.

        Returns ``front + [handoff] + pinned receipts + current turn``. The
        current turn starts at the last user message that is not a system event
        and is kept verbatim with its tool calls; the handoff
        (``conversation_summary_message``) carries the model-written summary,
        the code-collected references and images, and the recent user messages
        verbatim. Returned messages keep their original content and sequence
        metadata; final request preparation owns the model-specific tool
        previews. History with nothing before the current turn is returned
        unchanged.

        Args:
            history: Full message history. Each message may carry its source
                     DB part seq under the reserved ``_seq`` key; messages
                     without it (fresh user turns, synthesized summaries) are
                     treated as having no durable seq. Checkpoint persistence
                     requires the message just before the current turn to carry
                     a real seq.
            request: The conversation's own model, system messages and tools,
                which write the handoff.
            conversation_id: Conversation ID for checkpoint load/store.
            trigger_reason: Label stored on the visibility event so operators
                can tell the pre-request check from a manual request.
            persist_checkpoint: Whether to persist checkpoint updates.
            checkpoint_scope_key: Optional scoped checkpoint key. Sub-agent
                callers pass this so their compacted histories do not overwrite
                the parent conversation's root checkpoint.
            parent_call_id: When set, the durable compaction visibility event
                is scoped under this call_id so the timeline renders it nested
                inside the matching execution container (e.g. a sub-agent).
                Pass ``None`` for top-level conversation events.
            root_call_id: Root call_id for the execution chain that owns this
                compaction. Stored on the visibility event for replay.
        """
        if not history:
            return history

        # Checkpoint persistence needs at least one message with a real DB seq.
        has_real_seq = any(message_seq(msg) is not None for msg in history)
        needs_lock = bool(conversation_id and has_real_seq and persist_checkpoint)
        lock_key = f"{conversation_id}:{checkpoint_scope_key}" if checkpoint_scope_key else conversation_id
        async with self._get_conversation_lock(lock_key) if needs_lock else contextlib.nullcontext():
            return await self._compact_history_locked(
                history=history,
                request=request,
                conversation_id=conversation_id,
                persist_checkpoint=persist_checkpoint,
                checkpoint_scope_key=checkpoint_scope_key,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                trigger_reason=trigger_reason,
                trace_recorder=trace_recorder,
                trace_parent_call_id=trace_parent_call_id,
            )

    async def _compact_history_locked(
        self,
        *,
        history: list[dict[str, Any]],
        request: SummaryRequest,
        conversation_id: str | None,
        persist_checkpoint: bool,
        checkpoint_scope_key: str | None,
        parent_call_id: str | None,
        root_call_id: str | None,
        trigger_reason: str,
        trace_recorder: Any | None,
        trace_parent_call_id: str | None,
    ) -> list[dict[str, Any]]:
        return await _HistoryCompaction(
            manager=self,
            history=history,
            request=request,
            conversation_id=conversation_id,
            persist_checkpoint=persist_checkpoint,
            checkpoint_scope_key=checkpoint_scope_key,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            trigger_reason=trigger_reason,
            trace_recorder=trace_recorder,
            trace_parent_call_id=trace_parent_call_id,
        ).execute()

    @staticmethod
    def _current_turn_start(body_msgs: list[dict[str, Any]]) -> int:
        """Index of the message the current turn starts at: the last real user input.

        System events (compaction summaries and markers included) replay as
        user-role messages but are not user input. ``-1`` when the body holds
        no user input.
        """
        for index in range(len(body_msgs) - 1, -1, -1):
            message = body_msgs[index]
            if normalize_role(message.get("role")) == "user" and not is_system_event_message(message):
                return index
        return -1

    async def _recent_user_messages(
        self,
        previous: MemoryCheckpoint | None,
        summarized_messages: Sequence[dict[str, Any]],
        *,
        model: str,
    ) -> list[str]:
        """The newest user messages a handoff carries verbatim, oldest first.

        Candidates are the predecessor's carried messages followed by the user
        inputs among the newly summarized messages. At most ``keep_messages``
        are kept, newest first, while they fit ``recent_user_messages_max_tokens``.
        """
        candidates = list(previous.recent_user_messages if previous is not None else [])
        for message in summarized_messages:
            # Child-notice receipts and parent continuations replay as user-role
            # rows but are not the user's words; they compact like any history.
            if (
                normalize_role(message.get("role")) != "user"
                or is_system_event_message(message)
                or CHILD_NOTICE_RESULT_KEY in message
                or message.get(INJECTED_CONTINUATION_KEY)
            ):
                continue
            text = self._message_text(message)
            if text:
                candidates.append(text)
        kept: list[str] = []
        remaining = self.config.recent_user_messages_max_tokens
        for text in reversed(candidates[-self.config.keep_messages :] if self.config.keep_messages > 0 else []):
            tokens = await self.count_history_tokens([{"role": "user", "content": text}], model=model)
            if tokens > remaining:
                break
            remaining -= tokens
            kept.append(text)
        kept.reverse()
        return kept

    async def _portable_handoff(self, messages: list[dict[str, Any]], model: str) -> str:
        """Keep complete assistant answers for switches that cannot replay provider state.

        User inputs and retrieval references already travel in their own sections.
        Never transfer private reasoning, tool arguments or partial action requests.
        """
        prior, turns = self._extract_prior_summary(messages)
        remaining = self.config.summary_max_tokens
        kept: list[str] = []
        for message in reversed(turns):
            if len(kept) >= self.config.keep_messages:
                break
            if normalize_role(message.get("role")) != "assistant" or message.get("tool_calls"):
                continue
            text = sanitize_assistant_artifacts(self._message_text(message)).strip()
            if not text:
                continue
            tokens = await self.count_history_tokens([{"role": "assistant", "content": text}], model=model)
            if tokens > remaining:
                break
            kept.append(text)
            remaining -= tokens
        if prior and await self.count_history_tokens([{"role": "user", "content": prior}], model=model) <= remaining:
            kept.append(prior)
        return "Partial conversation history. Verify action outcomes from records before repeating work." + "".join(
            f"\n\nEarlier answer: {answer}" for answer in reversed(kept)
        )

    async def _native_compaction(
        self,
        *,
        request: SummaryRequest,
        old_msgs: list[dict[str, Any]],
        material_sink: dict[str, Any] | None,
    ) -> NativeCompactionRecord:
        """Compact ``old_msgs`` with the provider's ``/responses/compact`` endpoint and return the stored record.

        The request carries the conversation's own system messages and tools, so it shares its cached prefix; a
        prior compaction's items replay inside it to the same model and account. The provider's output is kept
        verbatim. A root compaction records the digest of the history it sent for the checkpoint commit to verify.
        """
        if not self.llm_service:
            raise RuntimeError("Native conversation compaction requires an LLM service")
        messages = await expand_owned_citation_messages(old_msgs, surface="history_compaction")
        response_metadata: dict[str, Any] = {}
        await asyncio.wait_for(
            self.llm_service.create_response(
                messages=[*request.system_messages, *strip_seq_keys(messages)],
                model=request.model,
                temperature=0.0,
                stream=False,
                tools=request.tools,
                response_metadata=response_metadata,
                reasoning=background_reasoning_for_model(request.model),
                compact=True,
            ),
            timeout=self.config.summary_timeout_seconds,
        )
        output = response_metadata["compaction_output"]
        if material_sink is not None:
            material_sink.update(
                native_compaction=True,
                messages=copy.deepcopy(messages),
                request_input_sha256=compaction_request_digest(messages),
            )
        return NativeCompactionRecord(
            provenance=NativeCompactionProvenance.model_validate(response_metadata["_reasoning_provenance"]),
            items=output["items"],
            billed_tokens=output["output_tokens"],
        )

    async def _resolve_summary_text(
        self,
        *,
        request: SummaryRequest,
        old_msgs: list[dict[str, Any]],
        existing_covered_count: int,
        target_covered_count: int,
        target_covered_seq: int,
        existing_checkpoint: MemoryCheckpoint | None,
        usage_context: LLMUsageContext | None = None,
        material_sink: dict[str, Any] | None = None,
    ) -> str:
        # When a prior compaction injected a summary message at the head of the
        # conversation, ``old_msgs[0]`` is that summary. Re-summarizing it would
        # waste tokens and drift quality — the rebuild branch extracts its
        # content as ``prior_summary`` and feeds only the *new* messages to the
        # LLM. The incremental branch carries the checkpoint's own summary and
        # re-extracts from the delta.
        async def _rebuild_summary(reason: str, level: str = "info", **extra: Any) -> str:
            prior_summary, real_old_msgs = self._extract_prior_summary(old_msgs)
            real_old_msgs = self._strip_history_compaction_markers(real_old_msgs)
            log = logger.warning if level == "warning" else logger.info
            log(reason, data={"message_count": len(real_old_msgs), **extra})
            if not real_old_msgs and prior_summary is not None:
                # Only the prior summary and compaction markers precede the
                # boundary: the rewritten handoff is that summary as stored.
                if material_sink is not None:
                    material_sink.update(
                        prior_summary=prior_summary,
                        messages=[],
                        summary_config=self.config.model_dump(),
                        prefix_tokens=request.prefix_tokens,
                        formatted_messages=[],
                    )
                return prior_summary
            return await self.summarize_messages(
                real_old_msgs,
                request=request,
                prior_summary=prior_summary,
                usage_context=usage_context,
                material_sink=material_sink,
            )

        if not existing_checkpoint:
            return await _rebuild_summary("Building fresh conversation summary")

        if not checkpoint_extends_incrementally(
            existing_checkpoint, keep_messages=self.config.keep_messages, summary_model=request.model
        ):
            return await _rebuild_summary("Checkpoint written under another model or policy; rewriting summary")

        if existing_checkpoint.covered_until_seq < 0:
            return await _rebuild_summary(
                "Checkpoint covered_until_seq out of range; rebuilding summary",
                level="warning",
                covered_until_seq=existing_checkpoint.covered_until_seq,
            )

        if existing_covered_count > target_covered_count:
            return await _rebuild_summary(
                "Checkpoint coverage exceeds target; rebuilding summary",
                covered_count=existing_covered_count,
                target_covered_count=target_covered_count,
            )

        base_summary = existing_checkpoint.summary_text
        if existing_covered_count == target_covered_count:
            return base_summary

        delta_msgs = old_msgs[existing_covered_count:]
        # A leading ``<conversation_summary>`` event message in the delta is a
        # durable record of an earlier compaction. Its seq is higher than the
        # messages it covers, so checkpoint coverage can never advance past
        # it. The base summary already encodes that content via
        # ``prior_summary``; including it again as a message-to-summarize
        # would re-summarize the existing summary alongside the new turns.
        _, delta_msgs = self._extract_prior_summary(delta_msgs)
        delta_msgs = self._strip_history_compaction_markers(delta_msgs)
        if not delta_msgs:
            if material_sink is not None:
                material_sink.update(
                    prior_summary=base_summary,
                    messages=[],
                    summary_config=self.config.model_dump(),
                    prefix_tokens=request.prefix_tokens,
                    formatted_messages=[],
                )
            return base_summary

        logger.info(
            "Updating summary incrementally",
            data={
                "covered_seq": existing_checkpoint.covered_until_seq,
                "target_seq": target_covered_seq,
                "delta_count": len(delta_msgs),
            },
        )
        return await self.summarize_messages(
            delta_msgs,
            request=request,
            prior_summary=base_summary,
            usage_context=usage_context,
            material_sink=material_sink,
        )

    def _build_checkpoint(
        self,
        *,
        summary_text: str,
        covered_until_seq: int,
        summary_model: str,
        summarized_images: list[SummarizedImage],
        references: list[SummaryReference],
        recent_user_messages: list[str],
        native_compaction: NativeCompactionRecord | None = None,
    ) -> MemoryCheckpoint:
        return MemoryCheckpoint(
            summary_text=summary_text.strip(),
            covered_until_seq=covered_until_seq,
            summarized_images=summarized_images,
            references=references,
            recent_user_messages=recent_user_messages,
            native_compaction=native_compaction,
            fingerprint=build_memory_checkpoint_fingerprint(
                keep_messages=self.config.keep_messages, summary_model=summary_model
            ),
        )

    async def _load_checkpoint(
        self,
        conversation_id: str | None,
        *,
        checkpoint_scope_key: str | None = None,
    ) -> MemoryCheckpoint | None:
        if not conversation_id:
            return None
        try:
            if checkpoint_scope_key:
                raw = await ConversationService.get_scoped_memory_checkpoint(conversation_id, checkpoint_scope_key)
            else:
                raw = await ConversationService.get_memory_checkpoint(conversation_id)
            if not isinstance(raw, dict):
                return None
            checkpoint = MemoryCheckpoint.model_validate(raw)
            sanitized_summary = sanitize_assistant_artifacts(checkpoint.summary_text)
            if sanitized_summary != checkpoint.summary_text:
                repaired_checkpoint = checkpoint.model_copy(
                    update={
                        "summary_text": sanitized_summary,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                repair_persisted = False
                try:
                    if checkpoint_scope_key:
                        repair_persisted = await ConversationService.compare_and_set_scoped_memory_checkpoint(
                            conversation_id=conversation_id,
                            scope_key=checkpoint_scope_key,
                            checkpoint=repaired_checkpoint.model_dump(),
                            expected_updated_at=checkpoint.updated_at,
                        )
                    else:
                        repair_persisted = await ConversationService.compare_and_set_memory_checkpoint(
                            conversation_id=conversation_id,
                            checkpoint=repaired_checkpoint.model_dump(),
                            expected_updated_at=checkpoint.updated_at,
                        )
                except (RuntimeError, ValueError, OSError) as e:
                    runtime_events.log_memory_checkpoint_repair_failed(
                        logger, conversation_id, checkpoint_scope_key, str(e)
                    )
                logger.warning(
                    "Sanitized stored memory checkpoint summary",
                    event="memory.checkpoint.summary_sanitized",
                    data={
                        "conversation_id": conversation_id,
                        "checkpoint_scope": checkpoint_scope_key,
                        "covered_until_seq": checkpoint.covered_until_seq,
                        "repair_persisted": repair_persisted,
                        "original_chars": len(checkpoint.summary_text),
                        "sanitized_chars": len(sanitized_summary),
                    },
                )
                checkpoint = repaired_checkpoint
            return checkpoint
        except (RuntimeError, ValueError, OSError) as e:
            runtime_events.log_memory_checkpoint_load_failed(logger, conversation_id, checkpoint_scope_key, str(e))
            return None

    async def _persist_checkpoint(
        self,
        *,
        conversation_id: str,
        checkpoint: MemoryCheckpoint,
        previous: MemoryCheckpoint | None,
        compacted_count: int,
        checkpoint_scope_key: str | None = None,
    ) -> bool:
        """Persist ``checkpoint`` via CAS. Returns whether this call won the write.

        ``True`` only when this call performed the winning compare-and-set. A
        concurrent writer that already advanced coverage to/past this boundary,
        an exhausted retry budget, or an error all return ``False`` so the
        caller can suppress duplicate timeline/context events for a checkpoint
        it did not actually write.

        ``checkpoint`` always comes from ``_build_checkpoint``, which stamps the
        current fingerprint, so it is compatible by construction. Only
        ``previous`` — read back from storage — can carry a stale policy.
        """
        if previous and (
            previous.covered_until_seq == checkpoint.covered_until_seq
            and previous.summary_text == checkpoint.summary_text
            and previous.fingerprint == checkpoint.fingerprint
        ):
            return False
        try:
            prior_covered_seq = previous.covered_until_seq if previous else -1
            expected_updated_at = previous.updated_at if previous else None
            for _attempt in range(self.MAX_CHECKPOINT_CAS_RETRIES):
                if checkpoint_scope_key:
                    updated = await ConversationService.compare_and_set_scoped_memory_checkpoint(
                        conversation_id=conversation_id,
                        scope_key=checkpoint_scope_key,
                        checkpoint=checkpoint.model_dump(),
                        expected_updated_at=expected_updated_at,
                    )
                else:
                    updated = await ConversationService.compare_and_set_memory_checkpoint(
                        conversation_id=conversation_id,
                        checkpoint=checkpoint.model_dump(),
                        expected_updated_at=expected_updated_at,
                    )
                if updated:
                    if checkpoint_scope_key is None and checkpoint.covered_until_seq > prior_covered_seq:
                        await self._write_compaction_context(
                            conversation_id,
                            checkpoint.covered_until_seq,
                            compacted_count,
                        )
                    return True

                latest = await self._load_checkpoint(conversation_id, checkpoint_scope_key=checkpoint_scope_key)
                if (
                    latest
                    and latest.covered_until_seq >= checkpoint.covered_until_seq
                    and latest.fingerprint == checkpoint.fingerprint
                ):
                    # Lost the CAS to a concurrent writer that already advanced
                    # coverage to/past this boundary. Log it so the suppressed
                    # compaction event leaves a trace when debugging races.
                    logger.info(
                        "Memory checkpoint CAS lost to concurrent writer; suppressing duplicate compaction event",
                        data={
                            "conversation_id": conversation_id,
                            "checkpoint_scope": checkpoint_scope_key,
                            "target_covered_seq": checkpoint.covered_until_seq,
                            "winner_covered_seq": latest.covered_until_seq,
                        },
                    )
                    return False
                # Refresh the CAS baseline from the reloaded row so the next
                # attempt's ``covered_until_seq > prior_covered_seq`` gate (which
                # decides whether to write the history_compacted context part)
                # compares against current coverage, not the stale ``previous``
                # snapshot — otherwise a concurrent writer that advanced coverage
                # could trigger a redundant (idempotent-by-part_id) upsert.
                if latest:
                    prior_covered_seq = latest.covered_until_seq
                expected_updated_at = latest.updated_at if latest else None

            runtime_events.log_memory_checkpoint_retries_exhausted(logger, conversation_id, checkpoint_scope_key)
            return False
        except (RuntimeError, ValueError, OSError) as e:
            runtime_events.log_memory_checkpoint_persist_failed(logger, conversation_id, checkpoint_scope_key, str(e))
            return False

    @staticmethod
    async def _write_compaction_context(conversation_id: str, covered_until_seq: int, compacted_count: int) -> None:
        try:
            await write_system_event(
                conversation_id=conversation_id,
                part_id=f"ctx_compaction_{conversation_id}_{covered_until_seq}",
                kind=SystemEventKind.HISTORY_COMPACTION_CONTEXT,
                trigger_display="History summarized",
                # ``show_in_history=False``: no model ever reads this body, so it
                # is a bookkeeping marker only. Model-facing compaction guidance
                # lives in the in-memory pruning notices.
                body="History summary checkpoint recorded.",
                metadata={
                    "covered_until_seq": covered_until_seq,
                    "compacted_count": compacted_count,
                    "summary_storage": "conversation.metadata.llm_memory_checkpoint.summary_text",
                },
            )
        except (RuntimeError, ValueError, OSError) as e:
            runtime_events.log_memory_compaction_context_persist_failed(logger, conversation_id, str(e))

    @staticmethod
    async def _record_compaction_event(
        *,
        conversation_id: str,
        compacted_count: int,
        covered_until_seq: int,
        parent_call_id: str | None,
        root_call_id: str | None,
        summary_text: str | None = None,
        trigger_reason: str | None = None,
    ) -> None:
        """Write a timeline-visible system_event row for this compaction pass.

        Scoped under ``parent_call_id`` (sub-agent's call_id) so the event
        renders nested in the matching execution container. ``None`` for
        main-agent compaction surfaces it at the top of the conversation.

        ``summary_text`` is the summary the agent now holds in place of the
        truncated messages; it is carried on the visible event so the UI can
        show what the agent believes about the compacted-away past instead of
        only a count.

        ``trigger_reason`` names the path that caused this compaction:
        ``context_budget`` for the pre-request check, ``manual`` for a user
        request, or ``None`` when the caller records no reason.
        """
        try:
            scope = parent_call_id or "root"
            metadata: dict[str, Any] = {
                "compacted_count": compacted_count,
                "covered_until_seq": covered_until_seq,
            }
            if summary_text and summary_text.strip():
                metadata["summary_text"] = summary_text.strip()
            if trigger_reason:
                metadata["trigger_reason"] = trigger_reason
            await write_system_event(
                conversation_id=conversation_id,
                part_id=f"ctx_compaction_visible_{conversation_id}_{scope}_{covered_until_seq}",
                kind=SystemEventKind.HISTORY_COMPACTION_VISIBLE,
                trigger_display=f"Compacted {compacted_count} earlier messages into a summary",
                # This durable body replays in history forever, including turns
                # where the full messages are present again — state it as a
                # permanently-true operational fact, not a claim about the
                # current context window.
                body=(
                    f"A history summary checkpoint was created here covering the preceding {compacted_count} messages."
                ),
                metadata=metadata,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
            )
        except (RuntimeError, ValueError, OSError) as e:
            runtime_events.log_memory_compaction_event_persist_failed(logger, conversation_id, str(e))

    @staticmethod
    def _split_body_messages(
        history: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Apply the same system-anchor projection used before memory compaction."""
        first_system = None
        body: list[dict[str, Any]] = []
        for index, message in enumerate(history):
            if (
                index == 0
                and first_system is None
                and not ConversationMemoryManager._is_conversation_summary_message(message)
                and (message.get("role") in (MessageRole.SYSTEM, "system") or is_system_event_message(message))
            ):
                first_system = message
            else:
                body.append(message)
        return first_system, body

    @staticmethod
    def _is_conversation_summary_message(message: dict[str, Any]) -> bool:
        # A prior compaction's summary replays as a user-role
        # ``conversation_summary_event`` (a ``<system_events>`` envelope
        # carrying a ``<conversation_summary>`` block). It must be treated as
        # replaceable body — not anchored as the leading system message —
        # so the next compaction folds it into ``prior_summary`` instead of
        # stacking a fresh summary in front of the stale one.
        #
        # Match the full ``system_event_block`` envelope the writer emits — the
        # message must START with ``<system_events>`` and carry the
        # ``<conversation_summary>`` block — so user/tool content that merely
        # mentions the tag is never mistaken for a system-generated summary.
        content = message.get("content")
        if not isinstance(content, str) or not content.lstrip().startswith("<system_events>"):
            return False
        return "<conversation_summary>" in content and "</conversation_summary>" in content

    @staticmethod
    def _is_history_compaction_marker_message(message: dict[str, Any]) -> bool:
        # Compaction persists two system-event markers whose seq is higher than
        # the messages they cover, so checkpoint coverage never advances past
        # them and they fall into the body the next compaction summarizes:
        #   - the hidden ``history_compacted`` context marker
        #     (``_write_compaction_context``), and
        #   - the visible ``history_compacted_visible`` timeline marker
        #     (``_record_compaction_event``).
        # Both replay to the LLM once via the history rebuilder but are framework
        # directives/notices, not conversation content — feeding either to the
        # summarizer wastes tokens and drifts the summary. This only excludes
        # them from the messages handed to the summary model; their LLM replay
        # and timeline rendering are unaffected.
        #
        # Match the full ``system_event_block`` envelope the writers emit — not a
        # bare tag substring — so user/tool content that happens to mention the
        # tag is never mistaken for a framework marker.
        content = message.get("content")
        return isinstance(content, str) and _COMPACTION_MARKER_RE.fullmatch(content.lstrip()) is not None

    @classmethod
    def _strip_history_compaction_markers(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [m for m in messages if not cls._is_history_compaction_marker_message(m)]

    @staticmethod
    def _extract_prior_summary(
        messages: list[dict[str, Any]],
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Detect a leading ``<conversation_summary>`` event message.

        The history rebuilder injects a previous summary as a user-role
        ``<system_events>`` message. When summarizing, treat it as a
        ``prior_summary`` so the LLM updates that summary rather than
        re-summarizing it. Returns ``(summary_text, remaining_messages)``;
        ``summary_text`` is ``None`` when ``messages[0]`` is not a summary
        event.
        """
        if not messages:
            return None, messages
        head = messages[0]
        # Only a genuine system-generated summary message (the ``<system_events>``
        # envelope produced by ``conversation_summary_event``) is a prior summary.
        # A user/tool turn whose content merely contains the
        # ``<conversation_summary>`` substring must not be mis-extracted and
        # dropped from the summary input.
        if not ConversationMemoryManager._is_conversation_summary_message(head):
            return None, messages
        content = head["content"]
        start = content.index("<conversation_summary>") + len("<conversation_summary>")
        end = content.index("</conversation_summary>")
        summary_text = sanitize_assistant_artifacts(content[start:end].strip())
        if not summary_text:
            return None, messages
        return summary_text, messages[1:]

    @staticmethod
    def _count_messages_covered_by_seq(seqs: list[int], seq_is_real: list[bool], covered_until_seq: int) -> int:
        """Positional count of body messages a checkpoint's seq covers.

        ``covered_until_seq`` is always a REAL (database) seq. Synthetic
        ordering keys assigned to None-seq messages (``last_seq + 1`` …) can
        collide with a later real part's seq, so a value-wise ``seq <= covered``
        comparison over the mixed list over/under-counts. Instead find the last
        index whose REAL seq is within coverage; every body message up to and
        including that index (synthetic ones included — they chronologically
        precede the covered boundary) is covered. Synthetic seqs are never
        compared against the checkpoint seq.
        """
        if covered_until_seq < 0:
            return 0
        last_covered_idx = -1
        for idx, (seq, is_real) in enumerate(zip(seqs, seq_is_real, strict=True)):
            if is_real and seq <= covered_until_seq:
                last_covered_idx = idx
        return last_covered_idx + 1

    async def _summary_groups_for_model(
        self, messages: list[dict[str, Any]], *, request: SummaryRequest, prior_summary: str | None
    ) -> list[list[dict[str, Any]]]:
        """Fit indivisible tool batches for summarization and source verification."""
        model = request.model
        messages = await self.fit_tool_messages_to_model(messages, model=model)
        turns = self._summary_message_groups(messages)
        for index, turn in enumerate(turns):
            result_count = sum(message.get("role") == "tool" for message in turn)
            if not result_count:
                continue
            # Nonempty placeholders charge the formatter's result labels, without the result payloads.
            fixed_messages = [
                {**message, "content": "0"} if message.get("role") == "tool" else message for message in turn
            ]
            fixed_prompt = self._build_summary_prompt(
                conversation_text="\n".join(self._format_messages(fixed_messages)),
                prior_summary=prior_summary if index == 0 else None,
            )
            fixed_tokens = await self._summary_prompt_tokens(fixed_prompt, model)
            result_budget = (self._summary_prompt_budget(request) - fixed_tokens) // result_count
            if result_budget <= 0:
                raise HistoryBudgetExceeded(
                    message_tokens=fixed_tokens,
                    budget_tokens=self._summary_prompt_budget(request),
                    model=model,
                )
            turns[index] = await self.fit_tool_messages_to_model(turn, model=model, max_result_tokens=result_budget)
        return turns

    async def summarize_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        request: SummaryRequest,
        prior_summary: str | None = None,
        usage_context: LLMUsageContext | None = None,
        material_sink: dict[str, Any] | None = None,
    ) -> str:
        messages = await expand_owned_citation_messages(messages, surface="history_compaction")
        turns = await self._summary_groups_for_model(messages, request=request, prior_summary=prior_summary)
        if material_sink is not None:
            material_sink.update(
                prior_summary=prior_summary,
                messages=copy.deepcopy(messages),
                summary_config=self.config.model_dump(),
                prefix_tokens=request.prefix_tokens,
                formatted_messages=[line for turn in turns for line in self._format_messages(turn)],
            )
        prompts: list[tuple[str, int]] = []
        start = 0
        budget = self._summary_prompt_budget(request)
        while start < len(turns):
            low = start + 1
            high = len(turns)
            best: tuple[int, str, int] | None = None
            while low <= high:
                end = (low + high) // 2
                candidate = [message for turn in turns[start:end] for message in turn]
                prompt = self._build_summary_prompt(
                    conversation_text="\n".join(self._format_messages(candidate)),
                    prior_summary=prior_summary if start == 0 else None,
                )
                prompt_tokens = await self._summary_prompt_tokens(prompt, request.model)
                if prompt_tokens <= budget:
                    best = end, prompt, prompt_tokens
                    low = end + 1
                else:
                    high = end - 1
            if best is None:
                turn = turns[start]
                prompt = self._build_summary_prompt(
                    conversation_text="\n".join(self._format_messages(turn)),
                    prior_summary=prior_summary if start == 0 else None,
                )
                raise HistoryBudgetExceeded(
                    message_tokens=await self._summary_prompt_tokens(prompt, request.model),
                    budget_tokens=budget,
                    model=request.model,
                )
            start, prompt, prompt_tokens = best
            prompts.append((prompt, prompt_tokens))

        summaries = [
            await self._run_summary_prompt(
                prompt,
                request=request,
                usage_context=usage_context,
                preflight_tokens=prompt_tokens,
            )
            for prompt, prompt_tokens in prompts
        ]
        if len(summaries) == 1:
            return summaries[0]
        return await self._reduce_summaries(summaries, request=request, usage_context=usage_context)

    async def _reduce_summaries(
        self,
        summaries: list[str],
        *,
        request: SummaryRequest,
        usage_context: LLMUsageContext | None,
    ) -> str:
        """Fold chunk handoffs into one, in batches the summarizer can read.

        The map step binary-searches every chunk prompt to fit the summarizer's
        window, but each chunk may emit up to ``summary_max_tokens`` of handoff,
        so joining all of them into a single reduce prompt is unbounded in the
        number of chunks. Reducing in budget-sized batches, and repeating until
        one handoff remains, keeps every reduce prompt inside the same budget
        the map step respects.

        Each pass merges at least two handoffs into one, so the list strictly
        shrinks and the loop terminates.
        """
        # The merge prompt's own instructions share the budget with the handoffs it merges.
        budget = self._summary_prompt_budget(request) - await self._summary_prompt_tokens(
            self._build_merge_prompt(["", ""]), request.model
        )
        while len(summaries) > 1:
            sizes = [await self._summary_prompt_tokens(summary, request.model) for summary in summaries]
            batches: list[list[str]] = []
            batch: list[str] = []
            batch_tokens = 0
            for summary, size in zip(summaries, sizes, strict=True):
                # A batch of one cannot make progress, so it is never flushed
                # early even if the pair overruns: a single handoff is capped at
                # ``summary_max_tokens``, far below the window.
                if len(batch) >= 2 and batch_tokens + size > budget:
                    batches.append(batch)
                    batch = []
                    batch_tokens = 0
                batch.append(summary)
                batch_tokens += size
            batches.append(batch)
            summaries = [
                batch[0]
                if len(batch) == 1
                else await self._run_summary_prompt(
                    self._build_merge_prompt(batch), request=request, usage_context=usage_context
                )
                for batch in batches
            ]
        return summaries[0]

    def _summary_prompt_budget(self, request: SummaryRequest) -> int:
        window = self.config.context_window_for(request.model)
        return max(0, window - self.config.summary_max_tokens - request.prefix_tokens)

    @staticmethod
    async def _summary_prompt_tokens(prompt: str, model: str) -> int:
        return await count_message_tokens([{"role": "user", "content": prompt}], model)

    async def _run_summary_prompt(
        self,
        prompt: str,
        *,
        request: SummaryRequest,
        usage_context: LLMUsageContext | None,
        preflight_tokens: int | None = None,
    ) -> str:
        prompt_tokens = preflight_tokens
        if prompt_tokens is None:
            prompt_tokens = await self._summary_prompt_tokens(prompt, request.model)
        if prompt_tokens > self._summary_prompt_budget(request):
            raise HistoryBudgetExceeded(
                message_tokens=prompt_tokens,
                budget_tokens=self._summary_prompt_budget(request),
                model=request.model,
            )
        # The conversation's tools are offered but not callable, so the request shares its cached prefix.
        tool_kwargs: dict[str, Any] = {"tools": request.tools, "tool_choice": "none"} if request.tools else {}
        response = await asyncio.wait_for(
            self.llm_service.create_chat_completion(
                messages=[*request.system_messages, {"role": "user", "content": prompt}],
                model=request.model,
                stream=False,
                **tool_kwargs,
                max_tokens=self.config.summary_max_tokens,
                reasoning=background_reasoning_for_model(request.model),
                context=usage_context,
            ),
            timeout=self.config.summary_timeout_seconds,
        )
        return self._extract_summary_text(response)

    @staticmethod
    def _summary_message_groups(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Keep each assistant tool-call batch with its results, independently of user turns."""
        groups: list[list[dict[str, Any]]] = []
        for message in messages:
            role = normalize_role(message.get("role"))
            if (
                role == "tool"
                and groups
                and normalize_role(groups[-1][0].get("role")) == "assistant"
                and groups[-1][0].get("tool_calls")
            ):
                groups[-1].append(message)
            else:
                groups.append([message])
        return groups

    def _build_summary_prompt(self, *, conversation_text: str, prior_summary: str | None) -> str:
        previous = ""
        if prior_summary and prior_summary.strip():
            previous = (
                "The previous handoff is below. Produce one updated handoff: keep every item that is still true,\n"
                "mark items that later messages changed as superseded (say what replaced them), and add what is new.\n"
                f"<previous_handoff>\n{escape_context_body(prior_summary.strip())}\n</previous_handoff>\n\n"
            )
        return (
            _HANDOFF_PREAMBLE
            + previous
            + "Messages to fold into the handoff:\n"
            + f"<messages>\n{escape_context_body(conversation_text)}\n</messages>\n\n"
            + _HANDOFF_SECTIONS.format(budget=self.config.summary_max_tokens)
        )

    def _build_merge_prompt(self, handoffs: list[str]) -> str:
        parts = "\n\n".join(
            f"<handoff part={index}>\n{escape_context_body(handoff.strip())}\n</handoff>"
            for index, handoff in enumerate(handoffs, start=1)
        )
        return (
            _HANDOFF_PREAMBLE
            + "The handoffs below each cover consecutive parts of the conversation, oldest first. Merge them into\n"
            "one handoff: keep every item that is still true, and where a later part changed an earlier item,\n"
            "keep the later one.\n"
            f"{parts}\n\n" + _HANDOFF_SECTIONS.format(budget=self.config.summary_max_tokens)
        )

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str:
        """A message's content as text: text parts joined, images as short placeholders."""
        content = render_child_notice_message(message).get("content", "")
        if isinstance(content, list) and all(
            isinstance(part, dict) and (part.get("type") == "text" or image_placeholder_text(part) is not None)
            for part in content
        ):
            # Text and images read as text: an image becomes a short placeholder, never its pixels.
            content = "\n".join(
                part["text"] if part.get("type") == "text" else image_placeholder_text(part) or "" for part in content
            )
        return ConversationMemoryManager._normalize_content(content)

    def _format_messages(self, messages: list[dict[str, Any]]) -> list[str]:
        formatted: list[str] = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content_text = self._message_text(msg)
            if role in (MessageRole.USER, "user"):
                if content_text:
                    formatted.append(f"User: {content_text}")
                continue

            if role in (MessageRole.ASSISTANT, "assistant"):
                if content_text:
                    # Scrub leaked tool-call artifacts so the summarizer never
                    # launders corrupted assistant text into a long-lived summary.
                    formatted.append(f"Assistant: {sanitize_assistant_artifacts(content_text)}")
                tool_calls = msg.get("tool_calls")
                for tc in tool_calls if isinstance(tool_calls, list) else []:
                    if not isinstance(tc, dict):
                        continue
                    func = tc.get("function") or {}
                    name = func.get("name") if isinstance(func, dict) else None
                    if not isinstance(name, str) or not name:
                        continue
                    arguments = func.get("arguments")
                    formatted.append(
                        f"Assistant tool call {name} (call id {tc.get('id')}): "
                        f"{arguments if isinstance(arguments, str) else self._normalize_content(arguments)}"
                    )
                continue

            if role in (MessageRole.TOOL, "tool"):
                if content_text:
                    formatted.append(f"Tool result (call id {msg.get('tool_call_id')}): {content_text}")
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
        """Extract the summarizer's text and scrub any leaked tool-call artifacts.

        The summary text is persisted in the memory checkpoint and replayed as
        a user-role ``conversation_summary_event`` every subsequent turn, so a
        leaked tool-call protocol in a summarizer response would poison the conversation
        indefinitely. Sanitizing here covers every summarizer call.
        """
        if not hasattr(response, "choices") or not response.choices:
            raise ValueError("Invalid LLM response format")
        message = getattr(response.choices[0], "message", None)
        content = getattr(message, "content", "")
        text = content.strip() if isinstance(content, str) else str(content).strip()
        return expand_citation_arguments(sanitize_assistant_artifacts(text), None)


@dataclass(eq=False, repr=False)
class _HistoryCompaction:
    """Compact one history prefix under the conversation lock and publish its checkpoint."""

    manager: ConversationMemoryManager
    history: list[dict[str, Any]]
    request: SummaryRequest
    conversation_id: str | None
    persist_checkpoint: bool
    checkpoint_scope_key: str | None
    parent_call_id: str | None
    root_call_id: str | None
    trigger_reason: str
    trace_recorder: Any | None
    trace_parent_call_id: str | None

    async def execute(self) -> list[dict[str, Any]]:
        self._index_messages()

        front: list[dict[str, Any]] = [self.first_system] if self.first_system is not None else []
        boundary = self.manager._current_turn_start(self.body_msgs)
        if boundary <= 0:
            return self.history

        # Root child-notice receipts no successful root run has consumed stay
        # verbatim, in original order, between the handoff and the current
        # turn; consumed receipts compact like any message.
        pinned_seqs = (
            pinned_receipt_seqs(self.conversation_id)
            if self.checkpoint_scope_key is None and self.parent_call_id is None
            else frozenset()
        )
        pinned_before = [
            self.body_msgs[index]
            for index in range(boundary)
            if self.body_seq_is_real[index] and self.body_seqs[index] in pinned_seqs
        ]
        if pinned_before:
            # Pinned receipts share the window with the request prefix and the handoff.
            pinned_tokens = await self.manager.count_history_tokens(pinned_before, model=self.request.model)
            pinned_room = (
                self.manager.config.context_window_for(self.request.model)
                - self.request.prefix_tokens
                - self.manager.config.summary_max_tokens
            )
            if pinned_tokens > pinned_room:
                raise HistoryBudgetExceeded(
                    message_tokens=pinned_tokens, budget_tokens=max(0, pinned_room), model=self.request.model
                )
        if not self.manager.llm_service:
            raise RuntimeError("Conversation history compaction requires a summarizer")
        current_turn = self.body_msgs[boundary:]
        self.old_msgs = self.body_msgs[:boundary]
        self.target_covered_count = boundary
        self.target_covered_seq = self.body_seqs[boundary - 1]
        self.target_covered_seq_is_real = self.body_seq_is_real[boundary - 1]
        # Reads only need a conversation plus at least one message carrying a
        # real DB part seq (``_seq`` on the dict); a synthetic boundary seq must
        # not suppress loading an existing checkpoint (otherwise every pass
        # re-summarizes from scratch). Only the durable WRITE is gated on the
        # boundary seq being real.
        can_load = bool(self.conversation_id and any(self.body_seq_is_real) and self.persist_checkpoint)
        self.can_persist = bool(can_load and self.target_covered_seq_is_real)

        self.existing_checkpoint = None
        if can_load:
            load_checkpoint_result: dict[str, Any] = {"checkpoint_scope": self.checkpoint_scope_key or "root"}
            with self.manager._trace_capture(
                self.trace_recorder,
                "load_memory_checkpoint",
                "Load memory checkpoint",
                result=load_checkpoint_result,
                parent_call_id=self.trace_parent_call_id,
            ):
                self.existing_checkpoint = await self.manager._load_checkpoint(
                    self.conversation_id,
                    checkpoint_scope_key=self.checkpoint_scope_key,
                )
                load_checkpoint_result["hit"] = self.existing_checkpoint is not None
                if self.existing_checkpoint is not None:
                    load_checkpoint_result["covered_until_seq"] = self.existing_checkpoint.covered_until_seq
                    load_checkpoint_result["summary_chars"] = len(self.existing_checkpoint.summary_text)

        self.existing_covered_count = (
            self.manager._count_messages_covered_by_seq(
                self.body_seqs, self.body_seq_is_real, self.existing_checkpoint.covered_until_seq
            )
            if self.existing_checkpoint is not None
            else 0
        )
        if (
            self.existing_checkpoint
            and self.existing_checkpoint.summary_text.strip()
            and self.existing_covered_count >= self.target_covered_count
        ):
            return front + [conversation_summary_message(self.existing_checkpoint)] + pinned_before + current_turn

        await self._capture_source()

        await self._summarize()

        # A checkpoint past the target belongs to a superseded branch; only a
        # checkpoint inside the target contributes what it already carries.
        carried = self.existing_checkpoint if self.existing_covered_count <= self.target_covered_count else None
        newly_summarized = self.old_msgs[self.existing_covered_count if carried is not None else 0 :]
        self.checkpoint = self.manager._build_checkpoint(
            summary_text=self.summary_text,
            covered_until_seq=self.target_covered_seq,
            summary_model=self.request.model,
            summarized_images=summarized_images_after(carried, self.old_msgs),
            references=summary_references_after(carried, newly_summarized),
            recent_user_messages=await self.manager._recent_user_messages(
                carried, newly_summarized, model=self.request.model
            ),
            native_compaction=self.native_compaction,
        )
        pruned_history = front + [conversation_summary_message(self.checkpoint)] + pinned_before + current_turn
        self.compacted_count = max(0, self.target_covered_count - self.existing_covered_count)

        await self._write_checkpoint()

        await self._emit_compaction_event()

        return pruned_history

    def _index_messages(self) -> None:
        # Anchor the FIRST system message (the agent's role/instructions) at
        # index 0. A leading prior-compaction summary is NOT an anchor: it is
        # body that this compaction replaces (folded into ``prior_summary``).
        self.first_system, self.body_msgs = self.manager._split_body_messages(self.history)
        self.body_seqs: list[int] = []
        self.body_seq_is_real: list[bool] = []

        last_seq = 0
        for index, msg in enumerate(self.history):
            seq = message_seq(msg)
            if isinstance(seq, int) and seq > last_seq:
                last_seq = seq
            if index == 0 and self.first_system is not None:
                continue
            if seq is None:
                # Missing seq values still need a stable, positive ordering key
                # so coverage counting preserves chronological order. They must
                # never become durable checkpoint coverage.
                last_seq += 1
                self.body_seqs.append(last_seq)
                self.body_seq_is_real.append(False)
                continue
            self.body_seqs.append(seq)
            self.body_seq_is_real.append(True)

    async def _capture_source(self) -> None:
        self.root_source = None
        self.covered_prefix = copy.deepcopy(self.old_msgs)
        self.summary_material: dict[str, Any] = {}
        if self.can_persist and self.checkpoint_scope_key is None and current_root_turn() is not None:
            async with tenant_session_scope(None) as session:  # boundary: commits before summarization I/O
                issuer = await response_write_fences.capture_current_writer_in_session(
                    session,
                    WriterIntentTarget(
                        kind="scope", conversation_id=self.conversation_id, root_call_id=self.root_call_id
                    ),
                )
                partition = (
                    await session.execute(
                        text("SELECT scope_partition_key FROM conversations WHERE id = :id FOR SHARE"),
                        {"id": self.conversation_id},
                    )
                ).scalar_one()
                await session.commit()
            self.root_source = (issuer.to_payload(), partition)

    async def _summarize(self) -> None:
        summary_result: dict[str, Any] = {
            "old_message_count": len(self.old_msgs),
            "has_checkpoint": self.existing_checkpoint is not None,
        }
        with self.manager._trace_capture(
            self.trace_recorder,
            "summarize_conversation_history",
            "Summarize conversation history",
            result=summary_result,
            parent_call_id=self.trace_parent_call_id,
        ):
            self.native_compaction: NativeCompactionRecord | None = None
            spec = get_model_spec(self.request.model)
            if spec is not None and spec.native_compaction == "responses_compact":
                self.native_compaction = await self.manager._native_compaction(
                    request=self.request,
                    old_msgs=self.old_msgs,
                    material_sink=self.summary_material if self.root_source is not None else None,
                )
                self.summary_text = await self.manager._portable_handoff(self.old_msgs, self.request.model)
                summary_result["native_compaction"] = True
            else:
                self.summary_text = await self.manager._resolve_summary_text(
                    request=self.request,
                    old_msgs=self.old_msgs,
                    existing_covered_count=self.existing_covered_count,
                    target_covered_count=self.target_covered_count,
                    target_covered_seq=self.target_covered_seq,
                    existing_checkpoint=self.existing_checkpoint,
                    material_sink=self.summary_material if self.root_source is not None else None,
                )
            summary_result["summary_chars"] = len(self.summary_text)
        if not self.summary_text.strip():
            raise RuntimeError("Conversation history compaction produced an empty summary")

    async def _write_checkpoint(self) -> None:
        self.checkpoint_written = False
        if self.can_persist:
            persist_result: dict[str, Any] = {
                "checkpoint_scope": self.checkpoint_scope_key or "root",
                "covered_until_seq": self.target_covered_seq,
            }
            with self.manager._trace_capture(
                self.trace_recorder,
                "persist_memory_checkpoint",
                "Persist memory checkpoint",
                result=persist_result,
                parent_call_id=self.trace_parent_call_id,
            ):
                if self.root_source is not None:
                    outcome = await checkpoint_source.compare_and_set_root_memory_checkpoint_source(
                        manager_type=ConversationMemoryManager,
                        conversation_id=self.conversation_id,
                        checkpoint=self.checkpoint.model_dump(),
                        expected_checkpoint=self.existing_checkpoint.model_dump() if self.existing_checkpoint else None,
                        issuer=self.root_source[0],
                        scope_partition_key=self.root_source[1],
                        covered_prefix=self.covered_prefix,
                        summary_material=self.summary_material,
                        compacted_count=self.compacted_count,
                        parent_call_id=self.parent_call_id,
                        root_call_id=self.root_call_id,
                        trigger_reason=self.trigger_reason,
                    )
                    if outcome != "checkpoint_written":
                        raise RuntimeError(f"Conversation history changed during compaction: {outcome}")
                    self.checkpoint_written = True
                else:
                    self.checkpoint_written = await self.manager._persist_checkpoint(
                        conversation_id=self.conversation_id,
                        checkpoint=self.checkpoint,
                        previous=self.existing_checkpoint,
                        compacted_count=self.compacted_count,
                        checkpoint_scope_key=self.checkpoint_scope_key,
                    )
                persist_result["written"] = self.checkpoint_written

    async def _emit_compaction_event(self) -> None:
        # Surface the compaction event on the timeline. Root compactions also
        # update the conversation-level lookup context; scoped sub-agent
        # compactions keep that state isolated but still produce a nested
        # visibility event. A source-verified root write records its events in
        # the same transaction.
        #
        # When this pass owns durable checkpoint state (``can_persist``), only
        # emit when it WON the checkpoint CAS: two concurrent turns can reach
        # this point with the same boundary, but only the writer that advanced
        # coverage should surface a "Compacted N messages" event — the loser
        # would otherwise duplicate it. Passes that persist nothing (sub-agents
        # with ``persist_checkpoint=False``) are not racing on a checkpoint, so
        # they emit whenever the boundary seq is real.
        emit_event = (self.checkpoint_written if self.can_persist else True) and self.root_source is None
        if self.conversation_id and self.compacted_count > 0 and emit_event and self.target_covered_seq_is_real:
            event_result: dict[str, Any] = {
                "compacted_count": self.compacted_count,
                "covered_until_seq": self.target_covered_seq,
            }
            with self.manager._trace_capture(
                self.trace_recorder,
                "record_memory_compaction_event",
                "Record memory compaction event",
                result=event_result,
                parent_call_id=self.trace_parent_call_id,
            ):
                await self.manager._record_compaction_event(
                    conversation_id=self.conversation_id,
                    compacted_count=self.compacted_count,
                    covered_until_seq=self.target_covered_seq,
                    summary_text=self.summary_text,
                    parent_call_id=self.parent_call_id,
                    root_call_id=self.root_call_id,
                    trigger_reason=self.trigger_reason,
                )
                event_result["recorded"] = True


_HANDOFF_PREAMBLE = """You are writing a handoff for another AI agent that will continue this conversation
with the user. That agent will see only: its system prompt, this handoff, the user's most recent messages verbatim,
and the tools it can call. Anything you leave out is gone unless it can be re-fetched by an id you keep.

Do not call tools. Use only facts present in the material below. Do not guess.
If something is uncertain or was never confirmed, write it under "Unverified".

"""

_HANDOFF_SECTIONS = """Write the handoff in exactly these sections, in this order.
Omit a section only if it has no content.

## Goal
The user's overall objective and their current open request, in one to three sentences.

## User instructions
Every instruction, preference, constraint or correction the user gave that still applies,
quoted verbatim in quotation marks, newest last. Include formatting, scope and "don't" instructions.

## Decisions
Choices made and why, including options the user rejected.

## Work completed
What has been done and its result, with the specific numbers, names and dates that matter.

## Key facts and identifiers
Exact identifiers copied character for character: record ids, names, emails, URLs, query terms,
filters, dates, amounts. Never shorten or reformat an id.

## References
For each artifact, file, cached or evicted tool result, KB document or attachment mentioned:
its id exactly as written (for example art_…, cr_…, call ids, file ids) and one line on what it holds.

## Errors and dead ends
What failed or returned nothing, and why, so it is not retried blindly.

## Open items and next step
What remains unresolved, and the next concrete step the agent should take.

## Unverified
Claims that were stated but not confirmed.

Keep the handoff under {budget} tokens; if it would not fit, drop superseded items from "Work completed" first.
Prefer exact facts over narrative."""
