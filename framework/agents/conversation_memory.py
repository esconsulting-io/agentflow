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
from datetime import datetime, timezone
import json
import threading
import time
from typing import Any
from weakref import WeakValueDictionary

from litellm.exceptions import ContextWindowExceededError as _LitellmContextWindowExceeded
from pydantic import BaseModel, ConfigDict, Field

from config.settings import (
    HISTORY_COMPACTION_THRESHOLD_PCT,
    HISTORY_KEEP_MESSAGES,
    HISTORY_RECENT_TAIL_PCT,
    HISTORY_SUMMARY_MAX_TOKENS,
    HISTORY_SUMMARY_TIMEOUT_SECONDS,
)
from framework.agents.message_seq import message_seq
from framework.artifacts.json_contract import canonical_json_hash
from framework.citations.egress import expand_citation_arguments, expand_owned_citation_messages
from framework.llm.litellm_service import _litellm_token_counter, _preserve_reasoning_content_for_dispatch
from framework.llm.model_registry import get_model_context_window
from framework.llm.reasoning import background_reasoning_for_model
from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, render_child_notice_message
from framework.models.enums import MessageRole, normalize_role
from framework.observability.usage_context import LLMUsageContext
from framework.prompts.system_context import conversation_summary_event, named_context_block
from framework.prompts.utils import sanitize_assistant_artifacts
from framework.services.child_notice_receipts import pinned_receipt_seqs
from framework.services.conversation_root_turn_service import detached_root_turn
from framework.services.system_events import SystemEventKind, write_system_event
from framework.utils.async_tasks import fire_and_forget
from framework.vision.attachment_images import (
    IMAGE_TOKEN_ESTIMATE,
    content_image_refs,
    count_attachment_images,
    image_placeholder_text,
    render_summarized_images,
    without_attachment_images,
)

logger = get_logger()

# ``(model, digest-of-counted-form)``. See ``_token_count_memo_key``.
TokenCountMemoKey = tuple[str, str]
# ``(kind, model, digest-of-payload)``. See ``_envelope_token_count``.
EnvelopeTokenMemoKey = tuple[str, str, str]

HISTORY_GAP_RETRIEVAL_DIRECTIVE = (
    "If the user references something outside your context, use search_current_conversation "
    "or a relevant domain tool to retrieve it before answering; only mention the gap "
    "if retrieval returns nothing relevant."
)

# A missing model-registry entry is a configuration failure. Keep history
# bounded until the registry is repaired instead of allowing an uncapped tail
# to reach an unknown provider context window.
UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS = 16_000


class HistoryBudgetExceeded(RuntimeError):
    """The recent tail can't be fit under ``max_history_tokens``.

    Two flavors:
    - ``message_tokens > 0``: a single message alone exceeds the per-message
      budget. Typically a tool returned more data than fits.
    - ``message_tokens == 0``: the tail collapsed to empty (every surviving
      message was an orphaned tool row that we had to drop). The caller should
      surface as a terminal user-facing error so the operator knows to ask for
      a smaller query, paginate, or use a model with a larger context window.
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


class ChainedContextCompactionUnsupported(_ContextPolicyError):
    """A provider-owned response chain crossed the local compaction threshold."""

    def __init__(
        self,
        *,
        context_tokens: int,
        output_reserve_tokens: int,
        policy_limit_tokens: int,
        model: str,
    ):
        super().__init__(
            context_tokens=context_tokens,
            output_reserve_tokens=output_reserve_tokens,
            policy_limit_tokens=policy_limit_tokens,
            model=model,
            message=(
                f"Chained context for model {model!r} is projected at {context_tokens:,} input + "
                f"{output_reserve_tokens:,} reserved output tokens, above the {policy_limit_tokens:,}-token "
                "compaction limit. AgentFlow cannot measure or locally compact provider-owned chain state; "
                "start a new conversation or use a route with native compaction."
            ),
        )


def _message_for_token_count(message: dict[str, Any], model: str) -> dict[str, Any]:
    """Render provider-visible reasoning payloads for LiteLLM's token counter.

    Invariant: the counted copy prices exactly the provider-visible payload —
    no more, no less. Reasoning that dispatch replays as content is rendered
    here as countable blocks, and the raw ``reasoning_content`` string is
    dropped in the same pass because dispatch drops it too
    (``_strip_internal_message_keys``). The one case that keeps the raw field on
    the wire is decided by ``_preserve_reasoning_content_for_dispatch``, the
    same predicate dispatch itself calls — so the branch that renders it as a
    countable block cannot drift out of step with the branch that sends it, and
    its reasoning is priced exactly once.
    """
    message = render_child_notice_message(message)
    provider = extract_provider(model, default=None)
    reasoning_blocks: list[dict[str, Any]] = []
    if provider == "anthropic":
        for block in message.get("thinking_blocks") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "thinking":
                reasoning_blocks.append(block)
            elif block.get("type") == "redacted_thinking":
                reasoning_blocks.append({"type": "thinking", "thinking": str(block.get("data") or "")})
    elif provider == "openai":
        payload = message.get("reasoning_items")
        if isinstance(payload, dict) and payload.get("model") == model:
            for item in payload.get("items") or []:
                if isinstance(item, dict) and isinstance(item.get("encrypted_content"), str):
                    reasoning_blocks.append({"type": "text", "text": item["encrypted_content"]})
    elif _preserve_reasoning_content_for_dispatch(message, model):
        reasoning_blocks.append({"type": "text", "text": message["reasoning_content"]})
    if not reasoning_blocks:
        if isinstance(message.get("reasoning_content"), str):
            stripped = dict(message)
            stripped.pop("reasoning_content", None)
            return stripped
        return message

    counted = dict(message)
    counted.pop("thinking_blocks", None)
    counted.pop("reasoning_items", None)
    counted.pop("reasoning_content", None)
    content = message.get("content")
    if isinstance(content, list):
        content_parts = list(content)
    elif content in (None, ""):
        content_parts = []
    else:
        content_parts = [{"type": "text", "text": str(content)}]
    counted["content"] = content_parts + reasoning_blocks
    return counted


def _count_message_tokens(messages: list[dict[str, Any]], model: str) -> int:
    """Estimate token count for ``messages`` using LiteLLM's token counter.

    Synchronous tiktoken encoding. Callers on the event loop must offload this
    via ``asyncio.to_thread`` — see ``count_message_tokens`` and
    ``fit_recent_tail_to_budget``.
    """
    # An image reference has no pixels until dispatch; charge each one a fixed provider-independent upper bound.
    return _litellm_token_counter(
        model=model,
        messages=[without_attachment_images(_message_for_token_count(message, model)) for message in messages],
    ) + IMAGE_TOKEN_ESTIMATE * count_attachment_images(messages)


async def count_message_tokens(messages: list[dict[str, Any]], model: str) -> int:
    """Async wrapper for :func:`_count_message_tokens`.

    tiktoken encoding of a long message list takes 50-200ms of pure CPU; run
    it off the event loop so concurrent chats are not stalled.
    """
    return await asyncio.to_thread(_count_message_tokens, messages, model)


def _token_count_memo_key(message: dict[str, Any], model: str) -> TokenCountMemoKey:
    """Key a per-message token count by model and the digest of its COUNTED form.

    The digest covers ``_message_for_token_count(message, model)`` — the exact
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
    return (model, canonical_json_hash(_message_for_token_count(message, model), coerce_unserializable=True))


def _per_message_token_counts(
    messages: list[dict[str, Any]],
    model: str,
    memo: "OrderedDict[TokenCountMemoKey, int]",
    memo_max_entries: int,
    memo_lock: "threading.Lock",
) -> list[int]:
    """Tokenize each message once, reusing prior counts via a stable memo key.

    Authoritative concurrency/safety contract for the token-count memo (the
    other touch points — ``fit_recent_tail_to_budget`` and the
    ``_token_count_memo`` / ``_token_memo_lock`` fields — point here):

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
        key = _token_count_memo_key(msg, model)
        with memo_lock:
            cached = memo.get(key)
            if cached is not None:
                memo.move_to_end(key)
                counts.append(cached)
                continue
        tokens = _count_message_tokens([msg], model)
        counts.append(tokens)
        with memo_lock:
            while len(memo) >= memo_max_entries:
                memo.popitem(last=False)
            memo[key] = tokens
    return counts


async def fit_recent_tail_to_budget(
    messages: list[dict[str, Any]],
    *,
    max_tokens: int | None,
    model: str,
    token_memo: "OrderedDict[TokenCountMemoKey, int] | None" = None,
    token_memo_max_entries: int = 0,
    token_memo_lock: "threading.Lock | None" = None,
) -> list[dict[str, Any]]:
    """Shrink the recent tail until token count fits ``max_tokens``.

    Returns an original suffix without rewriting or reordering its messages.
    Drops the OLDEST message in the tail one at a time, then keeps dropping if
    the new head is a ``tool`` message — orphaning a tool result without its
    preceding assistant turn would yield an invalid LLM request.

    If ``max_tokens`` is ``None`` (model has no registered context window) the
    input is returned unchanged. If the single most recent message alone
    exceeds ``max_tokens`` the single-message list is returned — the caller
    must detect this and surface a terminal error.

    If after dropping the tail consists only of orphaned ``tool`` messages
    (every surviving message was a tool row with no preceding assistant turn),
    returns ``[]`` so the caller can raise ``HistoryBudgetExceeded`` with a
    clear "tail collapsed" message rather than handing the LLM an invalid
    history that starts with ``tool``.

    Per-message token counts are computed once per message and reused across
    turns via ``token_memo``; concurrency contract: see
    ``_per_message_token_counts``.
    """
    if max_tokens is None or not messages:
        return messages
    memo: OrderedDict[TokenCountMemoKey, int] = token_memo if token_memo is not None else OrderedDict()
    # ``token_memo_max_entries`` sizes the caller-owned cross-turn memo; a
    # one-shot local memo only needs to hold this single call.
    memo_max_entries = token_memo_max_entries if token_memo is not None else len(messages)
    # Caller owns the cross-turn memo's lock; a one-shot local memo still runs
    # on a worker thread, so give it a fresh lock for one uniform code path.
    # Concurrency contract: see ``_per_message_token_counts``.
    memo_lock = token_memo_lock if token_memo_lock is not None else threading.Lock()
    # One thread hop for the entire per-message loop — not one per message.
    per_msg_tokens = await asyncio.to_thread(
        _per_message_token_counts, messages, model, memo, memo_max_entries, memo_lock
    )
    total = sum(per_msg_tokens)
    while messages and total > max_tokens:
        if len(messages) == 1:
            # Single-message-exceeds-budget case — caller decides what to do.
            break
        total -= per_msg_tokens.pop(0)
        messages = messages[1:]
        # Tool-boundary protection: a tool result without its preceding
        # assistant tool_calls turn is invalid. Drop until a non-tool head.
        while len(messages) > 1 and normalize_role(messages[0].get("role")) == "tool":
            total -= per_msg_tokens.pop(0)
            messages = messages[1:]
    # Trimming can leave a head of one-or-more orphan ``tool`` messages (the
    # in-loop guard keeps a non-tool message after it, but the surviving prefix
    # may still begin mid tool-turn). A leading ``tool`` with no preceding
    # assistant/tool_calls turn is an invalid LLM request, so strip every
    # leading orphan tool result.
    while messages and normalize_role(messages[0].get("role")) == "tool":
        messages = messages[1:]
    # The tail collapsed to nothing but orphaned tool rows. Signal the caller
    # (via empty list) to raise a terminal error.
    if not messages:
        return []
    return messages


class MemoryConfig(BaseModel):
    """Configuration for conversation memory management."""

    keep_messages: int = HISTORY_KEEP_MESSAGES
    enable_summarization: bool = True
    summary_max_tokens: int = HISTORY_SUMMARY_MAX_TOKENS
    summary_timeout_seconds: float = HISTORY_SUMMARY_TIMEOUT_SECONDS
    compaction_threshold_pct: float = HISTORY_COMPACTION_THRESHOLD_PCT
    recent_tail_pct: float = HISTORY_RECENT_TAIL_PCT

    @classmethod
    def from_agent(cls, agent: Any) -> "MemoryConfig":
        """Create MemoryConfig from an Agent's configuration."""
        cfg = agent.config
        return cls(
            keep_messages=cfg.keep_messages,
            enable_summarization=getattr(cfg, "enable_summarization", True),
            summary_max_tokens=getattr(cfg, "summary_max_tokens", HISTORY_SUMMARY_MAX_TOKENS),
        )

    def max_history_tokens_for(self, model: str, *, prefix_tokens: int = 0, summary_reserve_tokens: int = 0) -> int:
        """Compute per-call max tokens for the recent tail given the active model.

        An unregistered model is a configuration/registry failure, not a reason
        to send an uncapped history. It uses a conservative bounded window and
        emits a warning so the missing model metadata is visible to operators.

        The assembled history the recent tail joins is
        ``front (system) + [summary message] + recent tail``. All three share
        the model window. The tail target is ``recent_tail_pct`` of the window,
        but the system prefix and the summary live in the NON-tail portion, so
        the tail must also fit whatever is left after them:
        ``window - prefix_tokens - summary_reserve_tokens``. The budget is the
        smaller of those two — capping the tail by remaining room rather than
        subtracting prefix+summary from the percentage slice (which would
        double-charge the tail and collapse small-window models to zero).

        ``prefix_tokens`` is the measured token cost of the system prefix.
        ``summary_reserve_tokens`` is the window room to hold back for the
        summary: ``0`` when no summary is prepended this pass, and the summary's
        bounded size (``summary_max_tokens``) when one is — the summary text
        does not exist yet at fit time, and its cap is the tight upper bound on
        what it can occupy, so reserving the cap is what guarantees
        ``front + summary + tail`` fits the window. The single source of truth
        for the tail budget lives here.
        """
        window = self.context_window_for(model)
        budget = min(
            int(window * self.recent_tail_pct),
            window - prefix_tokens - summary_reserve_tokens,
        )
        return max(0, budget)

    def compaction_limit_for(self, model: str) -> tuple[int, int]:
        """Return the active context window and configured compaction limit."""
        window = self.context_window_for(model)
        return window, int(window * self.compaction_threshold_pct / 100)

    @staticmethod
    def context_window_for(model: str) -> int:
        """Resolve a model window, failing toward the conservative local cap."""
        window = get_model_context_window(model)
        if window is None:
            window = UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS
            logger.warning(
                "Model context window is not registered; applying conservative history cap",
                event="conversation_memory.context_window_unknown",
                data={"model": model, "fallback_context_window": window},
            )
        return window


class MemoryCheckpointFingerprint(BaseModel):
    """Policy identity for a persisted local summary checkpoint.

    Only inputs that can actually differ between two checkpoints belong here:
    the model that wrote the summary, the prompt that shaped it, and the
    retention policy that decided what it covers. A field with one possible
    value can never make two fingerprints differ, so it cannot invalidate
    anything — it only makes the identity look richer than it is.
    """

    summary_model: str
    prompt_version: str
    retention_policy: str


class SummarizedImage(BaseModel):
    """An uploaded image whose turn a checkpoint summarized; the model can reload it with view_file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file_id: str
    filename: str


class MemoryCheckpoint(BaseModel):
    """Persisted checkpoint for incremental conversation summarization."""

    summary_text: str = ""
    covered_until_seq: int = 0
    summarized_images: list[SummarizedImage] = Field(default_factory=list)
    fingerprint: MemoryCheckpointFingerprint | None = None
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# Bump when the summarization prompt changes in a way that makes existing
# summaries no longer represent what the current prompt would produce — which
# includes a change to the persisted checkpoint shape, since that is what a
# stored summary means.
SUMMARY_PROMPT_VERSION = "conversation-summary-v2"


def conversation_summary_message(summary_text: str, summarized_images: Sequence[SummarizedImage]) -> dict[str, Any]:
    """The user-role message that stands for summarized history, naming the images it covers."""
    content = conversation_summary_event(summary_text)
    if summarized_images:
        content += "\n\n" + named_context_block(
            "summarized_images", render_summarized_images([image.model_dump() for image in summarized_images])
        )
    return {"role": MessageRole.USER, "content": content}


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


def build_memory_checkpoint_fingerprint(*, keep_messages: int, summary_model: str) -> MemoryCheckpointFingerprint:
    """Build the canonical identity for a local summary checkpoint written by ``summary_model``."""
    return MemoryCheckpointFingerprint(
        summary_model=summary_model,
        prompt_version=SUMMARY_PROMPT_VERSION,
        retention_policy=f"keep_messages:{keep_messages}",
    )


def is_memory_checkpoint_compatible(
    checkpoint: MemoryCheckpoint, *, keep_messages: int, summary_model: str | None
) -> bool:
    """Return whether a persisted checkpoint belongs to the current policy.

    ``summary_model`` is the model the next summary would be written with. ``None``
    accepts a summary written by any model: a reader that only reuses a stored
    summary (history windowing) does not depend on which model wrote it.
    """
    fingerprint = checkpoint.fingerprint
    if fingerprint is None:
        return False
    return (
        fingerprint.prompt_version == SUMMARY_PROMPT_VERSION
        and fingerprint.retention_policy == f"keep_messages:{keep_messages}"
        and (summary_model is None or fingerprint.summary_model == summary_model)
    )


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
        # In-flight background summarization registry keyed by
        # ``(conversation_id, checkpoint_scope_key)`` mapping to the highest
        # ``target_covered_seq`` a pending task already targets. Dedups repeat
        # scheduling while a summary covering the same (or a later) boundary is
        # still running — every tool turn would otherwise schedule another full
        # summarizer LLM call. Per-manager-instance only; the CAS in
        # ``_persist_checkpoint`` remains the cross-surface write guard.
        self._inflight_summaries: dict[tuple[str, str | None], int] = {}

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
            lambda: _litellm_token_counter(model=model, messages=[], tools=tools) - self._base_template_tokens(model),
        )

    def _history_tokens(self, messages: list[dict[str, Any]], model: str) -> int:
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
            messages, model, self._token_count_memo, self.MAX_TOKEN_MEMO_ENTRIES, self._token_memo_lock
        )
        return sum(counts) - base * (len(messages) - 1)

    async def fit_tool_messages_to_model(self, messages: list[dict[str, Any]], *, model: str) -> list[dict[str, Any]]:
        """Fit in one worker hop, warming the same memo used by the final outbound guard."""
        from framework.tools.result_bounding import fit_tool_messages_to_model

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
        )

    async def count_history_tokens(self, messages: list[dict[str, Any]], *, model: str) -> int:
        """Count ``messages`` as LiteLLM would in one call, reusing the memo.

        Drop-in for ``count_message_tokens`` on the manager's hot paths (the
        turn-start system-prefix measurement, the final pre-dispatch guard).
        One thread hop for the whole list.
        """
        return await asyncio.to_thread(self._history_tokens, messages, model)

    async def count_outbound_context_tokens(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        model: str,
    ) -> int:
        """Count assembled provider input while reusing stable message counts."""
        message_tokens, tools_delta = await asyncio.gather(
            self.count_history_tokens(messages, model=model),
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

    async def manage_conversation_history(
        self,
        history: list[dict[str, Any]],
        *,
        conversation_id: str | None = None,
        persist_checkpoint: bool = True,
        checkpoint_scope_key: str | None = None,
        force_refresh_summary: bool = False,
        allow_background_cold_start: bool = False,
        summarize_even_if_under_limit: bool = False,
        allow_background_checkpoint_refresh: bool = True,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        active_model: str | None = None,
        trigger_reason: str | None = None,
        on_background_summarization_scheduled: Callable[[], None] | None = None,
        trace_recorder: Any | None = None,
        trace_parent_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Select retained history using the receiving model's fitted previews for sizing.

        Returned messages keep their original content and sequence metadata; final
        request preparation owns the model-specific tool previews.

        Args:
            history: Full message history. Each message may carry its source
                     DB part seq under the reserved ``_seq`` key; messages
                     without it (fresh user turns, synthesized summaries) are
                     treated as having no durable seq. Checkpoint persistence
                     requires at least one message with a real seq.
            conversation_id: Conversation ID for checkpoint load/store.
            persist_checkpoint: Whether to persist checkpoint updates.
            checkpoint_scope_key: Optional scoped checkpoint key. Sub-agent
                callers pass this so their compacted histories do not overwrite
                the parent conversation's root checkpoint.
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
                when the projected history is still under the automatic
                compaction window. Useful for explicit user actions such as
                "Summarize Chat History" without forcing a full checkpoint
                rebuild when a reusable checkpoint already exists.
            allow_background_checkpoint_refresh: When an existing checkpoint is
                stale, return it immediately and refresh it off the critical
                path. Disable this for explicit durable compaction jobs that
                must not report completion until the checkpoint is current.
            parent_call_id: When set, the durable compaction visibility event
                is scoped under this call_id so the timeline renders it nested
                inside the matching execution container (e.g. a sub-agent).
                Pass ``None`` for top-level conversation events.
            root_call_id: Root call_id for the execution chain that owns this
                compaction. Stored on the visibility event for replay.
            active_model: Model identifier used to size the per-call token
                ceiling on the recent tail. When ``None``, the default
                summarizer model sizes the local compaction trigger, while no
                provider-specific tail ceiling is applied. Pass the same model
                that will receive the returned history when available.
            trigger_reason: Optional label stored on the visibility event so
                operators can distinguish proactive/reactive/manual compaction
                paths in the timeline. Defaults to the local window path.
            on_background_summarization_scheduled: Optional callback invoked
                only after a detached summary task is successfully scheduled.
                Runtime callers use this to emit user-facing progress after
                scheduling is confirmed instead of before.
        """
        if not history:
            return history

        # Checkpoint persistence needs at least one message with a real DB seq.
        has_real_seq = any(message_seq(msg) is not None for msg in history)
        if conversation_id and has_real_seq and persist_checkpoint:
            lock_key = f"{conversation_id}:{checkpoint_scope_key}" if checkpoint_scope_key else conversation_id
            async with self._get_conversation_lock(lock_key):
                return await self._manage_history_core(
                    history=history,
                    conversation_id=conversation_id,
                    persist_checkpoint=True,
                    checkpoint_scope_key=checkpoint_scope_key,
                    force_refresh_summary=force_refresh_summary,
                    allow_background_cold_start=allow_background_cold_start,
                    summarize_even_if_under_limit=summarize_even_if_under_limit,
                    allow_background_checkpoint_refresh=allow_background_checkpoint_refresh,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    active_model=active_model,
                    trigger_reason=trigger_reason,
                    on_background_summarization_scheduled=on_background_summarization_scheduled,
                    trace_recorder=trace_recorder,
                    trace_parent_call_id=trace_parent_call_id,
                )

        return await self._manage_history_core(
            history=history,
            conversation_id=conversation_id,
            persist_checkpoint=persist_checkpoint,
            checkpoint_scope_key=checkpoint_scope_key,
            force_refresh_summary=force_refresh_summary,
            allow_background_cold_start=allow_background_cold_start,
            summarize_even_if_under_limit=summarize_even_if_under_limit,
            allow_background_checkpoint_refresh=allow_background_checkpoint_refresh,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            active_model=active_model,
            trigger_reason=trigger_reason,
            on_background_summarization_scheduled=on_background_summarization_scheduled,
            trace_recorder=trace_recorder,
            trace_parent_call_id=trace_parent_call_id,
        )

    async def reactive_recovery(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        conversation_id: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Aggressively shrink history after a ``ContextWindowExceededError``.

        Drops to the last ``keep_messages`` messages, fits them under the
        per-call token ceiling, and prepends a single summary covering
        everything before. Tool-boundary protection still applies.

        Delegates to :meth:`_manage_history_core` in ``recovery_mode`` so the
        anchor/trim/token-fit/summarize/event logic lives in one place; this
        mode forces the aggressive ``keep_messages`` trim, skips all checkpoint
        I/O (the proactive trigger owns checkpoint state), and records an
        informational ``reactive_context_exceeded`` timeline event.

        Raises ``HistoryBudgetExceeded`` when the trimmed tail collapses to a
        single oversized message — the caller must surface this as a terminal
        user-facing error so the operator knows to ask for a smaller query.
        """
        if not messages:
            return messages
        return await self._manage_history_core(
            history=messages,
            conversation_id=conversation_id,
            persist_checkpoint=False,
            checkpoint_scope_key=None,
            force_refresh_summary=False,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            active_model=model,
            trigger_reason="reactive_context_exceeded",
            recovery_mode=True,
        )

    async def _manage_history_core(
        self,
        *,
        history: list[dict[str, Any]],
        conversation_id: str | None,
        persist_checkpoint: bool,
        checkpoint_scope_key: str | None,
        force_refresh_summary: bool,
        allow_background_cold_start: bool = False,
        summarize_even_if_under_limit: bool = False,
        allow_background_checkpoint_refresh: bool = True,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        active_model: str | None = None,
        trigger_reason: str | None = None,
        on_background_summarization_scheduled: Callable[[], None] | None = None,
        recovery_mode: bool = False,
        trace_recorder: Any | None = None,
        trace_parent_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        # Recovery mode (post-``ContextWindowExceededError``) always shrinks
        # aggressively to the last ``keep_messages`` and never touches the
        # checkpoint — the proactive trigger owns durable checkpoint state.
        # Outside recovery, skip work while the projected history is still
        # below the active model's compaction window (and no explicit refresh
        # was requested). Direct callers that omit ``active_model`` use the
        # default summarizer model for this local trigger; message count is not
        # a compaction gate in Phase A.
        sizing_history: list[dict[str, Any]] | None = None
        if not recovery_mode and not force_refresh_summary and not summarize_even_if_under_limit:
            trigger_model = active_model or await self._resolve_summary_model()
            _context_window, trigger_tokens = self.config.compaction_limit_for(trigger_model)
            sizing_history = await self.fit_tool_messages_to_model(history, model=trigger_model)
            projected_tokens = await self.count_history_tokens(sizing_history, model=trigger_model)
            if projected_tokens <= trigger_tokens:
                return history

        # Anchor the FIRST system message (the agent's role/instructions) at
        # index 0. Any other system-role messages — including refinements
        # injected mid-conversation by the reflection loop — stay in their
        # original chronological position alongside the rest of the
        # conversation so the LLM sees the actual flow it was asked to act on.
        # A leading prior-compaction summary is NOT an anchor: it is body that
        # the next compaction replaces (folded into ``prior_summary``), so the
        # summary check runs before the system-event check.
        first_system, body_msgs = self._split_body_messages(history)
        body_seqs: list[int] = []
        body_seq_is_real: list[bool] = []

        last_seq = 0
        for index, msg in enumerate(history):
            seq = message_seq(msg)
            if isinstance(seq, int) and seq > last_seq:
                last_seq = seq
            if index == 0 and first_system is not None:
                continue
            if seq is None:
                # Missing seq values still need a stable, positive ordering key
                # so the pruning algorithm can preserve chronological order.
                # They must never become durable checkpoint coverage.
                last_seq += 1
                body_seqs.append(last_seq)
                body_seq_is_real.append(False)
                continue
            body_seqs.append(seq)
            body_seq_is_real.append(True)

        front: list[dict[str, Any]] = [first_system] if first_system is not None else []

        # Root child-notice receipts no successful root run has consumed stay
        # verbatim, in original order, beside the retained tail; consumed
        # receipts compact like any message.
        pinned_seqs = (
            pinned_receipt_seqs(conversation_id)
            if checkpoint_scope_key is None and parent_call_id is None
            else frozenset()
        )
        pinned_indexes = [
            index for index, seq in enumerate(body_seqs) if body_seq_is_real[index] and seq in pinned_seqs
        ]
        pinned_index_set = set(pinned_indexes)

        # ``_calculate_recent_count`` caps the tail at ``keep_messages``,
        # expanding past it only as far as needed to keep an assistant+tool turn
        # intact. That can retain marginally more than the old reactive ``min()``
        # cap, which could slice mid-turn and orphan a tool result. Recovery
        # differs only in that it runs unconditionally (no count threshold) and
        # skips checkpoint I/O, both handled elsewhere.
        num_recent = self._calculate_recent_count(body_msgs)
        recent_msgs = body_msgs[-num_recent:] if num_recent > 0 else []
        recent_first_idx = len(body_msgs) - len(recent_msgs)
        target_covered_count = max(0, recent_first_idx)

        # A real (LLM-produced) summary message is prepended this pass exactly
        # when there are older messages to cover AND summarization is enabled AND
        # a usable LLM service is present. With summarization disabled or no
        # ``llm_service``, the older-message paths below return a small notice
        # (or just the tail in recovery) — NOT a ``summary_max_tokens``-sized
        # summary — so the summary reserve must be zero in those cases or it
        # would shrink the tail budget to nothing on small-window models. This
        # boolean is the single source of truth for both the budget reserve and
        # the prepend decision so the two cannot drift.
        will_prepend_summary = bool(target_covered_count > 0 and self.config.enable_summarization and self.llm_service)

        if active_model is not None:
            # The system prefix shares the model window with the summary and the
            # recent tail. Reserve the prefix's measured tokens; reserve the
            # summary only when one will actually be prepended this pass. Its size
            # is bounded by the summary cap, which is the safe upper bound to
            # reserve before the summary text exists; ``max_history_tokens_for``
            # caps the tail by the room the window has left after prefix+summary,
            # so the reserve cannot starve the percentage-based tail slice on
            # small-window models.
            prefix_tokens = 0
            if front:
                prefix_result: dict[str, Any] = {"message_count": len(front), "model": active_model}
                with self._trace_capture(
                    trace_recorder,
                    "count_history_prefix_tokens",
                    "Count history prefix tokens",
                    result=prefix_result,
                    parent_call_id=trace_parent_call_id,
                ):
                    prefix_tokens = await self.count_history_tokens(front, model=active_model)
                    prefix_result["token_count"] = prefix_tokens
            summary_reserve = self.config.summary_max_tokens if will_prepend_summary else 0
            # Pinned receipts occupy the window like the prefix: reserve them
            # all, then fit only the ordinary tail into what remains.
            pinned_tokens = 0
            if pinned_indexes:
                pinned_tokens = await self.count_history_tokens(
                    [body_msgs[index] for index in pinned_indexes], model=active_model
                )
                pinned_room = self.config.context_window_for(active_model) - prefix_tokens - summary_reserve
                if pinned_tokens > pinned_room:
                    raise HistoryBudgetExceeded(
                        message_tokens=pinned_tokens, budget_tokens=max(0, pinned_room), model=active_model
                    )
            max_history_tokens = self.config.max_history_tokens_for(
                active_model, prefix_tokens=prefix_tokens + pinned_tokens, summary_reserve_tokens=summary_reserve
            )
            ordinary_indexes = [
                index for index in range(recent_first_idx, len(body_msgs)) if index not in pinned_index_set
            ]
            ordinary_recent = [body_msgs[index] for index in ordinary_indexes]
            if max_history_tokens is not None and ordinary_recent:
                fit_result: dict[str, Any] = {
                    "message_count": len(ordinary_recent),
                    "pinned_receipt_count": len(pinned_indexes),
                    "max_tokens": max_history_tokens,
                    "model": active_model,
                }
                with self._trace_capture(
                    trace_recorder,
                    "fit_recent_history_to_token_budget",
                    "Fit recent history to token budget",
                    result=fit_result,
                    parent_call_id=trace_parent_call_id,
                ):
                    # Size the same previews the receiving model sees. The selection
                    # still returns the original suffix, keeping saved content and seqs intact.
                    sizing_recent = (
                        [sizing_history[len(sizing_history) - len(body_msgs) + index] for index in ordinary_indexes]
                        if sizing_history is not None
                        else await self.fit_tool_messages_to_model(ordinary_recent, model=active_model)
                    )
                    fitted = await fit_recent_tail_to_budget(
                        sizing_recent,
                        max_tokens=max_history_tokens,
                        model=active_model,
                        token_memo=self._token_count_memo,
                        token_memo_max_entries=self.MAX_TOKEN_MEMO_ENTRIES,
                        token_memo_lock=self._token_memo_lock,
                    )
                    if not fitted:
                        # The latest unanswered tool turn is indivisible. Parallel
                        # results can each fit their 25% allowance but jointly exceed
                        # the recent-tail target. Keep that turn if the window has
                        # room after prefix/summary reserves; the outbound guard
                        # still enforces tool-schema and output-token reserves.
                        tool_turn_start = len(sizing_recent) - 1
                        while (
                            tool_turn_start > 0 and normalize_role(sizing_recent[tool_turn_start].get("role")) == "tool"
                        ):
                            tool_turn_start -= 1
                        tool_turn = sizing_recent[tool_turn_start:]
                        if (
                            normalize_role(tool_turn[0].get("role")) == "assistant"
                            and tool_turn[0].get("tool_calls")
                            and normalize_role(tool_turn[-1].get("role")) == "tool"
                        ):
                            tool_turn_tokens = await self.count_history_tokens(tool_turn, model=active_model)
                            available_tokens = (
                                self.config.context_window_for(active_model) - prefix_tokens - summary_reserve
                            )
                            if tool_turn_tokens <= available_tokens:
                                fitted = tool_turn
                                fit_result["retained_tool_turn_tokens"] = tool_turn_tokens
                    fit_result["retained_message_count"] = len(fitted)
                    fit_result["dropped_message_count"] = len(ordinary_recent) - len(fitted)
                if not fitted:
                    # Tail collapsed to empty (every surviving message was an
                    # orphaned tool row). Surface as terminal so the operator
                    # knows to retry rather than handing the LLM nothing.
                    raise HistoryBudgetExceeded(
                        message_tokens=0,
                        budget_tokens=max_history_tokens,
                        model=active_model,
                    )
                # Fitting drops only from the front, so the retained body is the
                # original suffix after the last dropped ordinary message; pinned
                # receipts inside the tail keep their positions.
                dropped = len(ordinary_recent) - len(fitted)
                if dropped:
                    target_covered_count = ordinary_indexes[dropped - 1] + 1
                recent_msgs = body_msgs[target_covered_count:]
                # Single-message tail that still exceeds budget — terminal.
                if len(fitted) == 1:
                    tail_result: dict[str, Any] = {"max_tokens": max_history_tokens, "model": active_model}
                    with self._trace_capture(
                        trace_recorder,
                        "validate_recent_tail_token_budget",
                        "Validate recent tail token budget",
                        result=tail_result,
                        parent_call_id=trace_parent_call_id,
                    ):
                        tokens = await self.count_history_tokens(fitted, model=active_model)
                        tail_result["token_count"] = tokens
                    if tokens > max_history_tokens:
                        raise HistoryBudgetExceeded(
                            message_tokens=tokens,
                            budget_tokens=max_history_tokens,
                            model=active_model,
                        )

        recent_msgs = [body_msgs[index] for index in pinned_indexes if index < target_covered_count] + recent_msgs
        if target_covered_count <= 0:
            return front + recent_msgs

        if not will_prepend_summary:
            if recovery_mode:
                # Recovery already shrank to the tail; with no summarizer there
                # is nothing to prepend, and a notice would only re-spend the
                # context the trim just reclaimed.
                return front + recent_msgs
            notice = (
                "[Note: Some earlier messages in this chat were dropped from the current context "
                f"because summarization is not available. {HISTORY_GAP_RETRIEVAL_DIRECTIVE}]"
            )
            return front + [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs

        old_msgs = body_msgs[:target_covered_count]
        target_covered_seq = body_seqs[target_covered_count - 1] if body_seqs else 0
        target_covered_seq_is_real = (
            bool(body_seq_is_real)
            and target_covered_count > 0
            and target_covered_count <= len(body_seq_is_real)
            and body_seq_is_real[target_covered_count - 1]
        )
        # Reads only need a conversation plus at least one message carrying a
        # real DB part seq (``_seq`` on the dict); a synthetic boundary seq must
        # not suppress loading an existing checkpoint (otherwise every pass
        # re-summarizes from scratch). Only the durable WRITE is gated on the
        # boundary seq being real. Recovery mode owns no checkpoint state.
        can_load = bool(conversation_id and any(body_seq_is_real) and persist_checkpoint and not recovery_mode)
        can_persist = bool(can_load and target_covered_seq_is_real)

        existing_checkpoint = None
        if can_load:
            load_checkpoint_result: dict[str, Any] = {"checkpoint_scope": checkpoint_scope_key or "root"}
            with self._trace_capture(
                trace_recorder,
                "load_memory_checkpoint",
                "Load memory checkpoint",
                result=load_checkpoint_result,
                parent_call_id=trace_parent_call_id,
            ):
                existing_checkpoint = await self._load_checkpoint(
                    conversation_id,
                    checkpoint_scope_key=checkpoint_scope_key,
                )
                load_checkpoint_result["hit"] = existing_checkpoint is not None
                if existing_checkpoint is not None:
                    load_checkpoint_result["covered_until_seq"] = existing_checkpoint.covered_until_seq
                    load_checkpoint_result["summary_chars"] = len(existing_checkpoint.summary_text)

        # Background summarization path: if a stale checkpoint exists, return
        # immediately with the stale summary + recent messages and schedule
        # an async update. Only block when there's NO existing checkpoint.
        if (
            existing_checkpoint
            and is_memory_checkpoint_compatible(
                existing_checkpoint, keep_messages=self.config.keep_messages, summary_model=None
            )
            and existing_checkpoint.summary_text.strip()
            and not force_refresh_summary
        ):
            # Check if checkpoint is stale (doesn't cover all old messages)
            covered_count = self._count_messages_covered_by_seq(
                body_seqs, body_seq_is_real, existing_checkpoint.covered_until_seq
            )
            checkpoint_is_stale = covered_count < target_covered_count
            if checkpoint_is_stale and allow_background_checkpoint_refresh:
                # Stale but usable — return immediately, update in background
                summary_msg = conversation_summary_message(
                    existing_checkpoint.summary_text, existing_checkpoint.summarized_images
                )
                if can_persist:
                    await self._schedule_background_summarization(
                        old_msgs=old_msgs,
                        conversation_seqs=body_seqs,
                        conversation_seq_is_real=body_seq_is_real,
                        target_covered_count=target_covered_count,
                        target_covered_seq=target_covered_seq,
                        existing_checkpoint=existing_checkpoint,
                        conversation_id=conversation_id,
                        checkpoint_scope_key=checkpoint_scope_key,
                        parent_call_id=parent_call_id,
                        root_call_id=root_call_id,
                        trigger_reason=trigger_reason,
                        on_scheduled=on_background_summarization_scheduled,
                    )
                # The checkpoint is stale: it does not cover every old message,
                # so the messages between ``gap_start`` and the recent tail are
                # dropped from context until the background refresh lands. Always
                # warn the LLM about that hole — ``checkpoint_is_stale`` is the
                # correct signal and is True here. ``gap_start`` is a REAL
                # (database) checkpoint seq; it is only value-comparable to the
                # first recent message's seq when that seq is also real (a
                # synthetic ordering key like ``last_seq + 1`` is not), so the
                # comparison may only refine the notice wording — never suppress it.
                gap_notice = {
                    "role": "system",
                    "content": (
                        "[Note: Some earlier messages in this chat are not fully reflected in the summary above yet. "
                        f"{HISTORY_GAP_RETRIEVAL_DIRECTIVE}]"
                    ),
                }
                return front + [summary_msg, gap_notice] + recent_msgs
            if not checkpoint_is_stale:
                # Checkpoint is current — use it directly
                summary_msg = conversation_summary_message(
                    existing_checkpoint.summary_text, existing_checkpoint.summarized_images
                )
                return front + [summary_msg] + recent_msgs

            # Stale checkpoint + disabled background refresh is the manual
            # compaction path: keep going so the synchronous summary below
            # covers the requested message range before returning success.

        # Cold-start path: no usable checkpoint, not a forced refresh, caller
        # opted in, and we have a conversation to persist against. Return tail
        # + notice immediately and build the first summary in the background so
        # TTFT stays flat the first time this conversation crosses
        # compaction window. The next turn will hit the checkpoint
        # fast path. When the caller has not opted in (default), fall through
        # to the synchronous summarization path below.
        if allow_background_cold_start and can_persist and not force_refresh_summary and existing_checkpoint is None:
            await self._schedule_background_summarization(
                old_msgs=old_msgs,
                conversation_seqs=body_seqs,
                conversation_seq_is_real=body_seq_is_real,
                target_covered_count=target_covered_count,
                target_covered_seq=target_covered_seq,
                existing_checkpoint=None,
                conversation_id=conversation_id,
                checkpoint_scope_key=checkpoint_scope_key,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                trigger_reason=trigger_reason,
                on_scheduled=on_background_summarization_scheduled,
            )
            notice = (
                "[Note: Some earlier messages in this chat are temporarily outside this turn's context "
                "while they are summarized in the background. "
                f"The summary will be available for the next turn. {HISTORY_GAP_RETRIEVAL_DIRECTIVE}]"
            )
            return front + [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs

        try:
            summary_result: dict[str, Any] = {
                "old_message_count": len(old_msgs),
                "has_checkpoint": existing_checkpoint is not None,
                "force_refresh": force_refresh_summary,
            }
            with self._trace_capture(
                trace_recorder,
                "summarize_conversation_history",
                "Summarize conversation history",
                result=summary_result,
                parent_call_id=trace_parent_call_id,
            ):
                summary_model = await self._resolve_summary_model()
                summary_text = await self._resolve_summary_text(
                    summary_model=summary_model,
                    old_msgs=old_msgs,
                    conversation_seqs=body_seqs,
                    conversation_seq_is_real=body_seq_is_real,
                    target_covered_count=target_covered_count,
                    target_covered_seq=target_covered_seq,
                    existing_checkpoint=existing_checkpoint,
                    force_refresh_summary=force_refresh_summary,
                )
                summary_result["summary_chars"] = len(summary_text)
        except HistoryBudgetExceeded:
            # A complete turn that cannot fit the summarizer's own request
            # budget is terminal. Do not replace this sizing error with a
            # misleading dropped-history notice.
            raise
        except (RuntimeError, ValueError, OSError, _LitellmContextWindowExceeded) as e:
            logger.warning(
                "Conversation summarization failed; using recent messages only",
                data={
                    "conversation_id": conversation_id,
                    "old_count": len(old_msgs),
                    "recent_count": len(recent_msgs),
                    "recovery_mode": recovery_mode,
                    "error": str(e),
                },
            )
            if recovery_mode:
                # Recovery already trimmed to the tail; a failed summary just
                # means no summary prefix — return the tail rather than adding
                # a "dropped messages" notice that itself costs context.
                return front + recent_msgs
            notice = (
                "[Note: Some earlier messages in this chat could not be summarized and were "
                f"dropped from the current context. {HISTORY_GAP_RETRIEVAL_DIRECTIVE}]"
            )
            return front + [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs

        if not summary_text.strip():
            notice = (
                "[Note: Some earlier messages in this chat could not be summarized and were "
                f"dropped from the current context. {HISTORY_GAP_RETRIEVAL_DIRECTIVE}]"
            )
            return front + [{"role": MessageRole.SYSTEM, "content": notice}] + recent_msgs

        summarized_images = summarized_images_after(existing_checkpoint, old_msgs)
        summary_msg = conversation_summary_message(summary_text, summarized_images)
        pruned_history = front + [summary_msg] + recent_msgs

        prior_covered_count = (
            self._count_messages_covered_by_seq(body_seqs, body_seq_is_real, existing_checkpoint.covered_until_seq)
            if existing_checkpoint
            else 0
        )
        compacted_count = max(0, target_covered_count - prior_covered_count)

        checkpoint_written = False
        if can_persist:
            checkpoint = self._build_checkpoint(
                summary_text=summary_text,
                covered_until_seq=target_covered_seq,
                summary_model=summary_model,
                summarized_images=summarized_images,
            )
            persist_result: dict[str, Any] = {
                "checkpoint_scope": checkpoint_scope_key or "root",
                "covered_until_seq": target_covered_seq,
            }
            with self._trace_capture(
                trace_recorder,
                "persist_memory_checkpoint",
                "Persist memory checkpoint",
                result=persist_result,
                parent_call_id=trace_parent_call_id,
            ):
                checkpoint_written = await self._persist_checkpoint(
                    conversation_id=conversation_id,
                    checkpoint=checkpoint,
                    previous=existing_checkpoint,
                    compacted_count=compacted_count,
                    checkpoint_scope_key=checkpoint_scope_key,
                )
                persist_result["written"] = checkpoint_written

        # Surface the compaction event on the timeline. Root compactions also
        # update the conversation-level lookup context; scoped sub-agent
        # compactions keep that state isolated but still produce a nested
        # visibility event. Recovery mode persists no checkpoint, so its event
        # uses ``time.monotonic_ns`` as an informational, collision-free
        # ``covered_until_seq`` and is not gated on a real boundary seq.
        #
        # When this pass owns durable checkpoint state (``can_persist``), only
        # emit when it WON the checkpoint CAS: two concurrent turns can reach
        # this point with the same boundary, but only the writer that advanced
        # coverage should surface a "Compacted N messages" event — the loser
        # would otherwise duplicate it. Decoupled passes that persist nothing
        # (sub-agents with ``persist_checkpoint=False``, recovery mode) are not
        # racing on a checkpoint, so they emit as before.
        emit_event = checkpoint_written if can_persist else True
        if conversation_id and compacted_count > 0 and emit_event:
            event_covered_seq = time.monotonic_ns() if recovery_mode else target_covered_seq
            if recovery_mode or target_covered_seq_is_real:
                event_result: dict[str, Any] = {
                    "compacted_count": compacted_count,
                    "covered_until_seq": event_covered_seq,
                }
                with self._trace_capture(
                    trace_recorder,
                    "record_memory_compaction_event",
                    "Record memory compaction event",
                    result=event_result,
                    parent_call_id=trace_parent_call_id,
                ):
                    await self._record_compaction_event(
                        conversation_id=conversation_id,
                        compacted_count=compacted_count,
                        covered_until_seq=event_covered_seq,
                        summary_text=summary_text,
                        parent_call_id=parent_call_id,
                        root_call_id=root_call_id,
                        trigger_reason=trigger_reason,
                    )
                    event_result["recorded"] = True

        return pruned_history

    async def _schedule_background_summarization(
        self,
        *,
        old_msgs: list[dict[str, Any]],
        conversation_seqs: list[int],
        conversation_seq_is_real: list[bool],
        target_covered_count: int,
        target_covered_seq: int,
        existing_checkpoint: MemoryCheckpoint | None,
        conversation_id: str,
        checkpoint_scope_key: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        trigger_reason: str | None = None,
        on_scheduled: Callable[[], None] | None = None,
    ) -> None:
        """Fire-and-forget background task to build or refresh a summary checkpoint.

        Handles both paths:
        - ``existing_checkpoint`` given → incremental update over the delta.
        - ``existing_checkpoint`` None → fresh full summary (cold start). This
          runs off the critical path so TTFT stays flat the first time a
          conversation crosses the local compaction window.

        Dedups against the in-flight registry: if a pending task already targets
        ``target_covered_seq`` or later, this is a no-op. The event loop is
        single-threaded, so the registry read/check/write below is atomic with
        respect to other schedule calls.
        """
        inflight_key = (conversation_id, checkpoint_scope_key)
        pending_seq = self._inflight_summaries.get(inflight_key)
        if pending_seq is not None and pending_seq >= target_covered_seq:
            logger.info(
                "Background summarization already pending for this boundary; skipping duplicate",
                data={
                    "conversation_id": conversation_id,
                    "checkpoint_scope": checkpoint_scope_key,
                    "pending_target_seq": pending_seq,
                    "requested_target_seq": target_covered_seq,
                },
            )
            return

        prior_covered_count = (
            self._count_messages_covered_by_seq(
                conversation_seqs, conversation_seq_is_real, existing_checkpoint.covered_until_seq
            )
            if existing_checkpoint
            else 0
        )
        compacted_count = max(0, target_covered_count - prior_covered_count)
        captured_old_msgs = copy.deepcopy(old_msgs)
        captured_covered_prefix = copy.deepcopy(captured_old_msgs)
        captured_previous_checkpoint = (
            existing_checkpoint.model_copy(deep=True) if existing_checkpoint is not None else None
        )
        captured_conversation_seqs = list(conversation_seqs)
        captured_sequence_is_real = list(conversation_seq_is_real)
        root_issuer: dict[str, Any] | None = None
        scope_partition_key: str | None = None
        if checkpoint_scope_key is None:
            from sqlalchemy import text

            from framework.database.connection import get_async_session
            from framework.services.response_write_fences import (
                WriterIntentTarget,
                capture_current_writer_in_session,
            )

            try:
                async with get_async_session() as session:
                    issuer = await capture_current_writer_in_session(
                        session,
                        WriterIntentTarget(
                            kind="scope",
                            conversation_id=conversation_id,
                            root_call_id=root_call_id,
                        ),
                    )
                    scope_partition_key = (
                        await session.execute(
                            text("SELECT scope_partition_key FROM conversations WHERE id = :conversation_id FOR SHARE"),
                            {"conversation_id": conversation_id},
                        )
                    ).scalar_one()
                    await session.commit()
                if issuer.job_id is None:
                    root_issuer = issuer.to_payload()
                if root_issuer is None:
                    return
            except (RuntimeError, ValueError, OSError) as exc:
                logger.warning(
                    "Background root summarization lacks a captured source owner",
                    data={"conversation_id": conversation_id, "error_type": type(exc).__name__},
                )
                return
        log_data = {
            "conversation_id": conversation_id,
            "checkpoint_scope": checkpoint_scope_key,
            "target_covered_seq": target_covered_seq,
            "compacted_count": compacted_count,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "trigger_reason": trigger_reason,
            "mode": "refresh" if existing_checkpoint else "cold_start",
            "root_generation": root_issuer["generation"] if root_issuer else None,
        }

        # The detached LLM call still needs concrete attribution/correlation;
        # asyncio task creation preserves agent contextvars, while this object
        # carries the durable conversation and originating root call ids.
        usage_context = LLMUsageContext(
            conversation_id=conversation_id,
            call_id=root_call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
        )

        async def _background_summarize():
            try:
                summary_material: dict[str, Any] = {}
                summary_model = await self._resolve_summary_model()
                summary_text = await self._resolve_summary_text(
                    summary_model=summary_model,
                    old_msgs=captured_old_msgs,
                    conversation_seqs=captured_conversation_seqs,
                    conversation_seq_is_real=captured_sequence_is_real,
                    target_covered_count=target_covered_count,
                    target_covered_seq=target_covered_seq,
                    existing_checkpoint=captured_previous_checkpoint,
                    force_refresh_summary=False,
                    usage_context=usage_context,
                    material_sink=summary_material,
                )
                if summary_text.strip():
                    checkpoint = self._build_checkpoint(
                        summary_text=summary_text,
                        covered_until_seq=target_covered_seq,
                        summary_model=summary_model,
                        summarized_images=summarized_images_after(captured_previous_checkpoint, captured_old_msgs),
                    )
                    root_atomic = checkpoint_scope_key is None and root_issuer is not None
                    if root_atomic:
                        covered_prefix = captured_covered_prefix
                        source_messages = summary_material.get("messages", [])
                        if (
                            not covered_prefix
                            or not source_messages
                            or covered_prefix[-1].get("_seq") != target_covered_seq
                        ):
                            checkpoint_outcome = "source_unverifiable"
                        else:
                            from framework.services.conversation_service import ConversationService

                            checkpoint_outcome = (
                                await ConversationService.compare_and_set_root_memory_checkpoint_source(
                                    conversation_id=conversation_id,
                                    checkpoint=checkpoint.model_dump(),
                                    expected_checkpoint=(
                                        captured_previous_checkpoint.model_dump()
                                        if captured_previous_checkpoint
                                        else None
                                    ),
                                    issuer=root_issuer,
                                    scope_partition_key=scope_partition_key,
                                    covered_prefix=covered_prefix,
                                    summary_material=summary_material,
                                    compacted_count=compacted_count,
                                    parent_call_id=parent_call_id,
                                    root_call_id=root_call_id,
                                    trigger_reason=trigger_reason,
                                )
                            )
                        checkpoint_written = checkpoint_outcome == "checkpoint_written"
                        if not checkpoint_written:
                            logger.info(
                                "Background root checkpoint was not persisted",
                                data={**log_data, "checkpoint_outcome": checkpoint_outcome},
                            )
                    else:
                        checkpoint_written = await self._persist_checkpoint(
                            conversation_id=conversation_id,
                            checkpoint=checkpoint,
                            previous=existing_checkpoint,
                            compacted_count=compacted_count,
                            checkpoint_scope_key=checkpoint_scope_key,
                        )
                    # Only the writer that won the checkpoint CAS surfaces the
                    # visible compaction event; a concurrent background task that
                    # lost the race must not duplicate it on the timeline.
                    if compacted_count > 0 and checkpoint_written and not root_atomic:
                        await self._record_compaction_event(
                            conversation_id=conversation_id,
                            compacted_count=compacted_count,
                            covered_until_seq=target_covered_seq,
                            summary_text=summary_text,
                            parent_call_id=parent_call_id,
                            root_call_id=root_call_id,
                            trigger_reason=trigger_reason,
                        )
                    logger.info(
                        "Background summarization completed",
                        data={**log_data, "checkpoint_persisted": checkpoint_written},
                    )
                else:
                    logger.warning(
                        "Background summarization completed without summary text",
                        data={**log_data, "checkpoint_persisted": False},
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - detached summarization must log any task crash.
                logger.warning(
                    "Background summarization failed",
                    data={**log_data, "error": str(e), "error_type": type(e).__name__},
                )
            finally:
                # Only clear if a later schedule has not raised the pending
                # boundary; otherwise the newer task owns the registry slot.
                if self._inflight_summaries.get(inflight_key) == target_covered_seq:
                    del self._inflight_summaries[inflight_key]

        self._inflight_summaries[inflight_key] = target_covered_seq
        logger.info("Background summarization scheduled", data=log_data)
        # Summarization outlives the turn that scheduled it, so it must not inherit that
        # turn's root-turn authority; the checkpoint CAS owns its write ordering.
        with detached_root_turn():
            fire_and_forget(
                _background_summarize(),
                description="background conversation summarization",
            )
        if on_scheduled is not None:
            try:
                on_scheduled()
            except Exception as e:  # noqa: BLE001 - callback is best-effort observability plumbing.
                logger.warning(
                    "Background summarization schedule callback failed",
                    data={**log_data, "error": str(e), "error_type": type(e).__name__},
                )
            else:
                logger.info("Background summarization schedule callback completed", data=log_data)

    async def _resolve_summary_text(
        self,
        *,
        summary_model: str,
        old_msgs: list[dict[str, Any]],
        conversation_seqs: list[int],
        conversation_seq_is_real: list[bool],
        target_covered_count: int,
        target_covered_seq: int,
        existing_checkpoint: MemoryCheckpoint | None,
        force_refresh_summary: bool,
        usage_context: LLMUsageContext | None = None,
        material_sink: dict[str, Any] | None = None,
    ) -> str:
        # When a prior compaction injected a summary message at the head of the
        # conversation, ``old_msgs[0]`` is that summary. Re-summarizing it would
        # waste tokens and drift quality — the rebuild branches below extract its
        # content as ``prior_summary`` and feed only the *new* messages to the
        # LLM. The incremental branch does not consume these (it carries the
        # checkpoint's ``base_summary`` and re-extracts from the delta), so the
        # extraction is computed lazily on the rebuild side only.
        async def _rebuild_summary(reason: str, level: str = "info", **extra: Any) -> str:
            prior_summary, real_old_msgs = self._extract_prior_summary(old_msgs)
            real_old_msgs = self._strip_history_compaction_markers(real_old_msgs)
            log = logger.warning if level == "warning" else logger.info
            log(reason, data={"message_count": len(real_old_msgs), **extra})
            return await self._summarize_messages(
                real_old_msgs,
                model=summary_model,
                prior_summary=prior_summary,
                usage_context=usage_context,
                material_sink=material_sink,
            )

        if force_refresh_summary or not existing_checkpoint:
            return await _rebuild_summary("Building fresh conversation summary")

        if not is_memory_checkpoint_compatible(
            existing_checkpoint, keep_messages=self.config.keep_messages, summary_model=summary_model
        ):
            return await _rebuild_summary("Checkpoint incompatible (config/prompt mismatch); rebuilding summary")

        if existing_checkpoint.covered_until_seq < 0:
            return await _rebuild_summary(
                "Checkpoint covered_until_seq out of range; rebuilding summary",
                level="warning",
                covered_until_seq=existing_checkpoint.covered_until_seq,
            )

        covered_count = self._count_messages_covered_by_seq(
            conversation_seqs, conversation_seq_is_real, existing_checkpoint.covered_until_seq
        )
        if covered_count > target_covered_count:
            return await _rebuild_summary(
                "Checkpoint coverage exceeds target; rebuilding summary",
                covered_count=covered_count,
                target_covered_count=target_covered_count,
            )

        base_summary = existing_checkpoint.summary_text
        if len(base_summary) > self.MAX_PRIOR_SUMMARY_CHARS:
            logger.info(f"Compacting oversized summary (chars={len(base_summary)})")
            base_summary = await self._compact_summary_text(
                base_summary, model=summary_model, usage_context=usage_context
            )

        if covered_count == target_covered_count:
            return base_summary

        delta_msgs = old_msgs[covered_count:]
        # A leading ``<conversation_summary>`` event message in the delta is a
        # durable record of an earlier compaction. Its seq is higher than the
        # messages it covers, so checkpoint coverage can never advance past
        # it. The base summary already encodes that content via
        # ``prior_summary``; including it again as a message-to-summarize
        # would re-summarize the existing summary alongside the new turns.
        _, delta_msgs = self._extract_prior_summary(delta_msgs)
        delta_msgs = self._strip_history_compaction_markers(delta_msgs)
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
        return await self._summarize_messages(
            delta_msgs,
            model=summary_model,
            prior_summary=base_summary,
            usage_context=usage_context,
            material_sink=material_sink,
        )

    @staticmethod
    async def _resolve_summary_model() -> str:
        """The model that writes history summaries: the tenant model waterfall with no explicit choice."""
        from framework.services.tenant_llm_service import resolve_task_model

        return (await resolve_task_model("conversation history compaction")).model

    def _build_checkpoint(
        self,
        *,
        summary_text: str,
        covered_until_seq: int,
        summary_model: str,
        summarized_images: list[SummarizedImage],
    ) -> MemoryCheckpoint:
        return MemoryCheckpoint(
            summary_text=summary_text.strip(),
            covered_until_seq=covered_until_seq,
            summarized_images=summarized_images,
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
            from framework.services.conversation_service import ConversationService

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
                    logger.warning(
                        "Failed to repair memory checkpoint summary",
                        data={
                            "conversation_id": conversation_id,
                            "checkpoint_scope": checkpoint_scope_key,
                            "error": str(e),
                        },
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
            logger.warning(
                "Failed to load memory checkpoint",
                data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope_key, "error": str(e)},
            )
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
            from framework.services.conversation_service import ConversationService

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

            logger.warning(
                "Failed to persist memory checkpoint after retries",
                data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope_key},
            )
            return False
        except (RuntimeError, ValueError, OSError) as e:
            logger.warning(
                "Failed to persist memory checkpoint",
                data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope_key, "error": str(e)},
            )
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
            logger.warning(
                "Failed to write compaction context",
                data={"conversation_id": conversation_id, "error": str(e)},
            )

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

        ``trigger_reason`` distinguishes the path that caused this compaction
        (proactive ``context_usage_threshold``, ``reactive_context_exceeded``,
        manual user request, or ``None`` for the local window default).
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
            logger.warning(
                "Failed to record compaction visibility event",
                data={"conversation_id": conversation_id, "error": str(e)},
            )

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
                and (
                    message.get("role") in (MessageRole.SYSTEM, "system")
                    or ConversationMemoryManager._is_system_event_message(message)
                )
            ):
                first_system = message
            else:
                body.append(message)
        return first_system, body

    @staticmethod
    def _is_system_event_message(message: dict[str, Any]) -> bool:
        # Durable system-event parts replay as user-role messages for provider
        # compatibility, but they must not count as actual user turns for
        # pruning or summarization.
        content = message.get("content")
        return isinstance(content, str) and "<system_events>" in content and "</system_events>" in content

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
        if not isinstance(content, str) or not content.lstrip().startswith("<system_events>"):
            return False
        return any(
            f"<{tag}>" in content and f"</{tag}>" in content
            for tag in ("history_compacted", "history_compacted_visible")
        )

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

    def _calculate_recent_count(self, messages: list[dict[str, Any]]) -> int:
        if not messages:
            return 0

        count = min(self.config.keep_messages, len(messages))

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
        model: str,
        prior_summary: str | None = None,
        usage_context: LLMUsageContext | None = None,
        material_sink: dict[str, Any] | None = None,
    ) -> str:
        messages = await expand_owned_citation_messages(messages, surface="history_compaction")
        turns = self._complete_turns(messages)
        if material_sink is not None:
            material_sink.update(
                prior_summary=prior_summary,
                messages=copy.deepcopy(messages),
                formatted_messages=[line for turn in turns for line in self._format_messages(turn)],
            )
        prompts: list[tuple[str, int]] = []
        start = 0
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
                prompt_tokens = await self._summary_prompt_tokens(prompt, model)
                if prompt_tokens <= self._summary_prompt_budget(model):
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
                    message_tokens=await self._summary_prompt_tokens(prompt, model),
                    budget_tokens=self._summary_prompt_budget(model),
                    model=model,
                )
            start, prompt, prompt_tokens = best
            prompts.append((prompt, prompt_tokens))

        summaries = [
            await self._run_summary_prompt(
                prompt,
                model=model,
                usage_context=usage_context,
                preflight_tokens=prompt_tokens,
            )
            for prompt, prompt_tokens in prompts
        ]
        if len(summaries) == 1:
            return summaries[0]
        return await self._reduce_summaries(summaries, model=model, usage_context=usage_context)

    async def _reduce_summaries(
        self,
        summaries: list[str],
        *,
        model: str,
        usage_context: LLMUsageContext | None,
    ) -> str:
        """Fold chunk summaries into one, in batches the summarizer can read.

        The map step binary-searches every chunk prompt to fit the summarizer's
        window, but each chunk may emit up to ``summary_max_tokens`` of summary,
        so joining all of them into a single reduce prompt is unbounded in the
        number of chunks — a long enough conversation made compaction itself
        raise ``HistoryBudgetExceeded``. Reducing in budget-sized batches, and
        repeating until one summary remains, keeps every reduce prompt inside
        the same budget the map step respects.

        Each pass merges at least two summaries into one, so the list strictly
        shrinks and the loop terminates.
        """
        budget = self._summary_prompt_budget(model, output_tokens=self._compact_output_tokens())
        while len(summaries) > 1:
            sizes = [await self._summary_prompt_tokens(summary, model) for summary in summaries]
            batches: list[list[str]] = []
            batch: list[str] = []
            batch_tokens = 0
            for summary, size in zip(summaries, sizes, strict=True):
                # A batch of one cannot make progress, so it is never flushed
                # early even if the pair overruns: a single summary is capped at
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
                else await self._compact_summary_text("\n\n".join(batch), model=model, usage_context=usage_context)
                for batch in batches
            ]
        return summaries[0]

    def _compact_output_tokens(self) -> int:
        return min(self.config.summary_max_tokens, 2_000)

    def _summary_prompt_budget(self, model: str, *, output_tokens: int | None = None) -> int:
        window = self.config.context_window_for(model)
        reserve = self.config.summary_max_tokens if output_tokens is None else output_tokens
        return max(0, window - reserve)

    @staticmethod
    async def _summary_prompt_tokens(prompt: str, model: str) -> int:
        return await count_message_tokens([{"role": "user", "content": prompt}], model)

    async def _run_summary_prompt(
        self,
        prompt: str,
        *,
        model: str,
        usage_context: LLMUsageContext | None,
        output_tokens: int | None = None,
        preflight_tokens: int | None = None,
    ) -> str:
        max_tokens = self.config.summary_max_tokens if output_tokens is None else output_tokens
        prompt_tokens = preflight_tokens
        if prompt_tokens is None:
            prompt_tokens = await self._summary_prompt_tokens(prompt, model)
        if prompt_tokens > self._summary_prompt_budget(model, output_tokens=max_tokens):
            raise HistoryBudgetExceeded(
                message_tokens=prompt_tokens,
                budget_tokens=self._summary_prompt_budget(model, output_tokens=max_tokens),
                model=model,
            )
        response = await asyncio.wait_for(
            self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=model,
                stream=False,
                max_tokens=max_tokens,
                reasoning=background_reasoning_for_model(model),
                context=usage_context,
            ),
            timeout=self.config.summary_timeout_seconds,
        )
        return self._extract_summary_text(response)

    async def _compact_summary_text(
        self,
        summary_text: str,
        *,
        model: str,
        usage_context: LLMUsageContext | None = None,
    ) -> str:
        prompt = f"""Condense this running conversation summary while preserving key facts:
- The user's original request and any constraints they stated
- Decisions made and why
- Tool call outcomes and how they informed next steps
- What was accomplished and what remains unresolved

Keep it concise and faithful. Do not add new information.

Summary to condense:
{summary_text}

Condensed summary:"""

        compacted = await self._run_summary_prompt(
            prompt,
            model=model,
            usage_context=usage_context,
            output_tokens=self._compact_output_tokens(),
        )
        return compacted if compacted.strip() else summary_text

    @staticmethod
    def _complete_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Group messages without splitting assistant tool calls from results."""
        turns: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        waiting_for_tools = False
        for message in messages:
            role = normalize_role(message.get("role"))
            if role == "user" and current and not waiting_for_tools:
                turns.append(current)
                current = []
            current.append(message)
            if role == "assistant":
                waiting_for_tools = bool(message.get("tool_calls"))
            elif role == "tool":
                waiting_for_tools = False
        if current:
            turns.append(current)
        return turns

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
            content = render_child_notice_message(msg).get("content", "")
            if isinstance(content, list) and all(
                isinstance(part, dict) and (part.get("type") == "text" or image_placeholder_text(part) is not None)
                for part in content
            ):
                # Text and images read as text: an image becomes a short placeholder, never its pixels.
                content = "\n".join(
                    part["text"] if part.get("type") == "text" else image_placeholder_text(part) for part in content
                )
            content_text = self._normalize_content(content)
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
                    # Scrub leaked tool-call artifacts so the summarizer never
                    # launders corrupted assistant text into a long-lived summary.
                    formatted.append(f"Assistant: {sanitize_assistant_artifacts(content_text)}")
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
        """Extract the summarizer's text and scrub any leaked tool-call artifacts.

        The summary text is persisted in the memory checkpoint and replayed as
        a user-role ``conversation_summary_event`` every subsequent turn, so a
        leaked tool-call protocol in a summarizer response would poison the conversation
        indefinitely. Sanitizing here covers both ``_summarize_messages`` and
        ``_compact_summary_text``.
        """
        if not hasattr(response, "choices") or not response.choices:
            raise ValueError("Invalid LLM response format")
        message = getattr(response.choices[0], "message", None)
        content = getattr(message, "content", "")
        text = content.strip() if isinstance(content, str) else str(content).strip()
        return expand_citation_arguments(sanitize_assistant_artifacts(text), None)
