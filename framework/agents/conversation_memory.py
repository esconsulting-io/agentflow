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
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
import threading
from typing import Any, Literal
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field

from config.settings import (
    HISTORY_COMPACTION_THRESHOLD_PCT,
    HISTORY_KEEP_MESSAGES,
    HISTORY_RECENT_USER_MESSAGES_MAX_TOKENS,
    HISTORY_SUMMARY_MAX_TOKENS,
    HISTORY_SUMMARY_TIMEOUT_SECONDS,
)
from framework.agents.message_seq import message_seq, strip_seq_keys
from framework.artifacts.json_contract import canonical_json_hash
from framework.citations.egress import expand_citation_arguments, expand_owned_citation_messages
from framework.database.connection import get_async_session
from framework.llm.litellm_service import (
    NATIVE_COMPACTION_KEY,
    REASONING_PROVENANCE_KEY,
    ReasoningReplayScope,
    _litellm_token_counter,
    native_compaction_replays_to,
    reasoning_artifacts_replay_to,
)
from framework.llm.model_registry import get_model_context_window, get_model_spec, model_max_output_tokens
from framework.llm.reasoning import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, render_child_notice_message
from framework.models.enums import INJECTED_CONTINUATION_KEY, MessageRole, normalize_role
from framework.observability.usage_context import LLMUsageContext
from framework.prompts.system_context import conversation_summary_event, escape_context_body, named_context_block
from framework.prompts.utils import sanitize_assistant_artifacts
from framework.services.child_notice_receipts import pinned_receipt_seqs
from framework.services.system_events import SystemEventKind, write_system_event
from framework.vision.attachment_images import (
    IMAGE_TOKEN_ESTIMATE,
    content_image_refs,
    count_attachment_images,
    image_placeholder_text,
    render_summarized_images,
    without_attachment_images,
)

logger = get_logger()

# Persisted system events carry the same canonical send-time envelope as user turns.
_COMPACTION_MARKER_RE = re.compile(
    r'\A(?:<turn_context>\n<sent_at utc="[^"\n]+"/>\n</turn_context>\n\n)?'
    r"<system_events>\s*<(?P<tag>history_compacted|history_compacted_visible)>.*</(?P=tag)>\s*</system_events>\Z",
    re.DOTALL,
)

# ``(model, digest-of-counted-form)``. See ``_token_count_memo_key``.
TokenCountMemoKey = tuple[str, str]
# ``(kind, model, digest-of-payload)``. See ``_envelope_token_count``.
EnvelopeTokenMemoKey = tuple[str, str, str]

# A missing model-registry entry is a configuration failure. Keep history
# bounded until the registry is repaired instead of allowing an uncapped tail
# to reach an unknown provider context window.
UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS = 16_000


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


_REASONING_MESSAGE_KEYS = ("thinking_blocks", "reasoning_items", "reasoning_content", REASONING_PROVENANCE_KEY)


def _replayed_artifact_kind(message: dict[str, Any], replay_scope: ReasoningReplayScope | None) -> str:
    """The reasoning artifact kind ``message`` replays in a request with ``replay_scope``.

    The dispatch fence's own predicate decides it, so an artifact the fence withholds (another model, provider
    account or, for a prefix-bound model, tool set) is priced at nothing. Without a scope nothing replays.
    """
    if replay_scope is None or not reasoning_artifacts_replay_to(
        message,
        target_model=replay_scope.model,
        provider_account=replay_scope.provider_account,
        tools_digest=replay_scope.tools_digest,
    ):
        return "none"
    spec = get_model_spec(replay_scope.model)
    return spec.reasoning_artifact if spec is not None else "none"


def _replayed_native_compaction(
    message: dict[str, Any], replay_scope: ReasoningReplayScope | None
) -> dict[str, Any] | None:
    """The compaction record ``message`` sends in place of its text, by the dispatch fence's own predicate."""
    if replay_scope is None or not native_compaction_replays_to(
        message, target_model=replay_scope.model, provider_account=replay_scope.provider_account
    ):
        return None
    return message[NATIVE_COMPACTION_KEY]


def _message_for_token_count(message: dict[str, Any], replay_scope: ReasoningReplayScope | None) -> dict[str, Any]:
    """Render provider-visible reasoning payloads for LiteLLM's token counter.

    The counted copy prices the reasoning dispatch replays to ``model``: signed
    thinking blocks and plaintext tool-turn reasoning as text, encrypted items at
    their billed size (``_encrypted_reasoning_billed_tokens``). Every other
    reasoning representation is dropped, as dispatch drops it.
    """
    message = render_child_notice_message(message)
    if NATIVE_COMPACTION_KEY in message:
        record = _replayed_native_compaction(message, replay_scope)
        if record is None:
            return {key: value for key, value in message.items() if key != NATIVE_COMPACTION_KEY}
        # Every item dispatch sends is counted: the compaction item at its billed size
        # (``_encrypted_reasoning_billed_tokens``), every other kept item as its text, or as JSON when it has none.
        kept_text: list[str] = []
        for item in record["items"]:
            if item.get("role") in ("system", "developer") or item.get("type") == "compaction":
                continue
            texts = [
                part["text"]
                for part in item.get("content") or []
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            kept_text.append("\n\n".join(texts) if texts else json.dumps(item, sort_keys=True))
        return {"role": message["role"], "content": "\n\n".join(kept_text)}
    kind = _replayed_artifact_kind(message, replay_scope)
    reasoning_blocks: list[dict[str, Any]] = []
    if kind == "signed_block":
        for block in message.get("thinking_blocks") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "thinking":
                reasoning_blocks.append(block)
            elif block.get("type") == "redacted_thinking":
                reasoning_blocks.append({"type": "thinking", "thinking": str(block.get("data") or "")})
    elif (
        kind == "plaintext"
        and message.get("role") == MessageRole.ASSISTANT
        and message.get("tool_calls")
        and isinstance(message.get("reasoning_content"), str)
    ):
        reasoning_blocks.append({"type": "text", "text": message["reasoning_content"]})
    if not any(key in message for key in _REASONING_MESSAGE_KEYS):
        return message

    counted = {key: value for key, value in message.items() if key not in _REASONING_MESSAGE_KEYS}
    if not reasoning_blocks:
        return counted
    content = message.get("content")
    if isinstance(content, list):
        content_parts = list(content)
    elif content in (None, ""):
        content_parts = []
    else:
        content_parts = [{"type": "text", "text": str(content)}]
    counted["content"] = content_parts + reasoning_blocks
    return counted


def _encrypted_reasoning_billed_tokens(message: dict[str, Any], replay_scope: ReasoningReplayScope | None) -> int:
    """Billed size of the encrypted reasoning a message replays to ``model``.

    A replayed encrypted item is billed at the reasoning tokens that produced
    it, which is far below its ciphertext length.
    """
    record = _replayed_native_compaction(message, replay_scope)
    if record is not None:
        return record["billed_tokens"]
    if _replayed_artifact_kind(message, replay_scope) != "encrypted_item" or not message.get("reasoning_items"):
        return 0
    tokens = message["reasoning_items"].get("reasoning_tokens")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        raise ValueError(f"Encrypted reasoning has an invalid reasoning_tokens value: {tokens!r}")
    return tokens


def _count_message_tokens(
    messages: list[dict[str, Any]], model: str, replay_scope: ReasoningReplayScope | None = None
) -> int:
    """Estimate token count for ``messages`` using LiteLLM's token counter.

    ``replay_scope`` is the request the messages are sent in; its reasoning artifacts are priced only when the
    dispatch fence would send them. Messages measured outside a request carry no replayed reasoning.

    Synchronous tiktoken encoding. Callers on the event loop must offload this
    via ``asyncio.to_thread`` — see ``count_message_tokens``.
    """
    # An image reference has no pixels until dispatch; charge each one a fixed provider-independent upper bound.
    return (
        _litellm_token_counter(
            model=model,
            messages=[
                without_attachment_images(_message_for_token_count(message, replay_scope)) for message in messages
            ],
        )
        + IMAGE_TOKEN_ESTIMATE * count_attachment_images(messages)
        + sum(_encrypted_reasoning_billed_tokens(message, replay_scope) for message in messages)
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


class MemoryConfig(BaseModel):
    """Configuration for conversation memory management."""

    keep_messages: int = HISTORY_KEEP_MESSAGES
    recent_user_messages_max_tokens: int = HISTORY_RECENT_USER_MESSAGES_MAX_TOKENS
    summary_max_tokens: int = HISTORY_SUMMARY_MAX_TOKENS
    summary_timeout_seconds: float = HISTORY_SUMMARY_TIMEOUT_SECONDS
    compaction_threshold_pct: float = HISTORY_COMPACTION_THRESHOLD_PCT

    @classmethod
    def from_agent(cls, agent: Any) -> "MemoryConfig":
        """Create MemoryConfig from an Agent's configuration."""
        cfg = agent.config
        return cls(
            keep_messages=cfg.keep_messages,
        )

    def compaction_limit_for(self, model: str) -> tuple[int, int]:
        """Return the active context window and configured compaction limit."""
        window = self.context_window_for(model)
        return window, int(window * self.compaction_threshold_pct / 100)

    def output_token_limit_for(self, model: str, max_tokens: int | None) -> int:
        """Return the output limit an agent turn on ``model`` sends.

        The limit is ``max_tokens`` when set, else the model's catalog maximum
        output, capped at half the compaction limit. The pre-request context
        check admits input up to the compaction limit minus this value, so the cap
        keeps that input budget positive and input plus output inside the context
        window, which OpenRouter and pre-4.5 Claude models enforce by rejecting
        the request.
        """
        requested = max_tokens if max_tokens is not None else model_max_output_tokens(model)
        _, policy_limit_tokens = self.compaction_limit_for(model)
        return min(requested, policy_limit_tokens // 2)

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


class SummaryReference(BaseModel):
    """A re-fetchable id from summarized turns, collected by code so it survives exactly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    kind: Literal["tool_call", "artifact", "cached_result", "attachment"]
    label: str


class NativeCompactionProvenance(BaseModel):
    """The model, provider account and tool-set digest a provider compaction was produced under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str
    account: str | None
    tools_digest: str


class NativeCompactionRecord(BaseModel):
    """The provider's own compaction of a checkpoint's covered messages.

    ``items`` are the provider's output items verbatim; ``billed_tokens`` is the
    output the compact call billed, which is what replaying the items costs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provenance: NativeCompactionProvenance
    items: list[dict[str, Any]] = Field(min_length=1)
    billed_tokens: int = Field(ge=0)


class MemoryCheckpoint(BaseModel):
    """Persisted checkpoint for incremental conversation summarization.

    ``summary_text`` is the model-written handoff for every message up to
    ``covered_until_seq``. ``recent_user_messages`` and ``references`` are
    collected by code from the same messages and rendered beside it verbatim.
    Checkpoints written before those fields existed load with them empty.
    """

    summary_text: str = ""
    covered_until_seq: int = 0
    summarized_images: list[SummarizedImage] = Field(default_factory=list)
    references: list[SummaryReference] = Field(default_factory=list)
    recent_user_messages: list[str] = Field(default_factory=list)
    # The provider's own compaction of the covered messages, when the model offers
    # it (``ModelSpec.native_compaction``). The same model and provider account
    # receive its items in place of ``summary_text``.
    native_compaction: NativeCompactionRecord | None = None
    fingerprint: MemoryCheckpointFingerprint | None = None
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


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
_REFERENCE_KIND_HINTS = {
    "tool_call": "re-fetch its result with get_cached_result(cache_id=<id>)",
    "artifact": "read it with read_artifact",
    "cached_result": "re-fetch it with get_cached_result(cache_id=<id>)",
    "attachment": "read it with read_attachment",
}


def conversation_summary_message(checkpoint: MemoryCheckpoint) -> dict[str, Any]:
    """The user-role message that stands for every message a checkpoint covers.

    It holds the model-written handoff, then the code-collected references and
    images, then the recent user messages verbatim. The current turn follows it
    directly, so no earlier assistant turn or reasoning precedes the new request.
    """
    content = conversation_summary_event(checkpoint.summary_text)
    if checkpoint.references:
        lines = [
            f"- {reference.id} ({reference.label}): {_REFERENCE_KIND_HINTS[reference.kind]}"
            for reference in checkpoint.references
        ]
        content += "\n\n" + named_context_block(
            "summary_references",
            "Ids from the summarized turns, copied exactly:\n" + "\n".join(lines),
        )
    if checkpoint.summarized_images:
        content += "\n\n" + named_context_block(
            "summarized_images",
            render_summarized_images([image.model_dump() for image in checkpoint.summarized_images]),
        )
    if checkpoint.recent_user_messages:
        content += "\n\n" + named_context_block(
            "recent_user_messages",
            "The user's most recent earlier messages, verbatim and oldest first:\n\n"
            + "\n\n".join(named_context_block("user_message", message) for message in checkpoint.recent_user_messages),
        )
    message: dict[str, Any] = {"role": MessageRole.USER, "content": content}
    if checkpoint.native_compaction is not None:
        message[NATIVE_COMPACTION_KEY] = checkpoint.native_compaction.model_dump(mode="json")
    return message


def compaction_request_digest(messages: list[dict[str, Any]]) -> str:
    """Digest of the history a provider compaction request carried, in the root checkpoint's source serialization.

    Recorded when the request is sent and recomputed by the source-verified checkpoint commit from the history it
    rebuilds; a different digest means the compacted history is not the stored one.
    """
    from framework.database.postgresql import PostgreSQLDatabase

    return hashlib.sha256(
        PostgreSQLDatabase._checkpoint_source_json(strip_seq_keys(messages)).encode("utf-8")
    ).hexdigest()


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


@dataclass(frozen=True)
class SummaryRequest:
    """The model call that writes a handoff.

    It is the conversation's own request shape: the model that receives the
    compacted history, its stored system messages and its tool schemas (offered
    with ``tool_choice="none"``), so the summary request shares the
    conversation's cached prefix. ``prefix_tokens`` is the measured size of the
    system messages plus tool schemas; it is withheld from every summary
    prompt's budget.
    """

    model: str
    system_messages: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] | None = None
    prefix_tokens: int = 0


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
            lambda: _litellm_token_counter(model=model, messages=[], tools=tools) - self._base_template_tokens(model),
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
        # Anchor the FIRST system message (the agent's role/instructions) at
        # index 0. A leading prior-compaction summary is NOT an anchor: it is
        # body that this compaction replaces (folded into ``prior_summary``).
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
                # so coverage counting preserves chronological order. They must
                # never become durable checkpoint coverage.
                last_seq += 1
                body_seqs.append(last_seq)
                body_seq_is_real.append(False)
                continue
            body_seqs.append(seq)
            body_seq_is_real.append(True)

        front: list[dict[str, Any]] = [first_system] if first_system is not None else []
        boundary = self._current_turn_start(body_msgs)
        if boundary <= 0:
            return history

        # Root child-notice receipts no successful root run has consumed stay
        # verbatim, in original order, between the handoff and the current
        # turn; consumed receipts compact like any message.
        pinned_seqs = (
            pinned_receipt_seqs(conversation_id)
            if checkpoint_scope_key is None and parent_call_id is None
            else frozenset()
        )
        pinned_before = [
            body_msgs[index] for index in range(boundary) if body_seq_is_real[index] and body_seqs[index] in pinned_seqs
        ]
        if pinned_before:
            # Pinned receipts share the window with the request prefix and the handoff.
            pinned_tokens = await self.count_history_tokens(pinned_before, model=request.model)
            pinned_room = (
                self.config.context_window_for(request.model) - request.prefix_tokens - self.config.summary_max_tokens
            )
            if pinned_tokens > pinned_room:
                raise HistoryBudgetExceeded(
                    message_tokens=pinned_tokens, budget_tokens=max(0, pinned_room), model=request.model
                )
        if not self.llm_service:
            raise RuntimeError("Conversation history compaction requires a summarizer")
        current_turn = body_msgs[boundary:]
        old_msgs = body_msgs[:boundary]
        target_covered_count = boundary
        target_covered_seq = body_seqs[boundary - 1]
        target_covered_seq_is_real = body_seq_is_real[boundary - 1]
        # Reads only need a conversation plus at least one message carrying a
        # real DB part seq (``_seq`` on the dict); a synthetic boundary seq must
        # not suppress loading an existing checkpoint (otherwise every pass
        # re-summarizes from scratch). Only the durable WRITE is gated on the
        # boundary seq being real.
        can_load = bool(conversation_id and any(body_seq_is_real) and persist_checkpoint)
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

        existing_covered_count = (
            self._count_messages_covered_by_seq(body_seqs, body_seq_is_real, existing_checkpoint.covered_until_seq)
            if existing_checkpoint is not None
            else 0
        )
        if (
            existing_checkpoint
            and existing_checkpoint.summary_text.strip()
            and existing_covered_count >= target_covered_count
        ):
            return front + [conversation_summary_message(existing_checkpoint)] + pinned_before + current_turn

        from framework.services.conversation_root_turn_service import current_root_turn

        root_source = None
        covered_prefix = copy.deepcopy(old_msgs)
        summary_material: dict[str, Any] = {}
        if can_persist and checkpoint_scope_key is None and current_root_turn() is not None:
            from sqlalchemy import text

            from framework.services.response_write_fences import WriterIntentTarget, capture_current_writer_in_session

            async with get_async_session() as session:
                issuer = await capture_current_writer_in_session(
                    session,
                    WriterIntentTarget(kind="scope", conversation_id=conversation_id, root_call_id=root_call_id),
                )
                partition = (
                    await session.execute(
                        text("SELECT scope_partition_key FROM conversations WHERE id = :id FOR SHARE"),
                        {"id": conversation_id},
                    )
                ).scalar_one()
                await session.commit()
            root_source = (issuer.to_payload(), partition)

        summary_result: dict[str, Any] = {
            "old_message_count": len(old_msgs),
            "has_checkpoint": existing_checkpoint is not None,
        }
        with self._trace_capture(
            trace_recorder,
            "summarize_conversation_history",
            "Summarize conversation history",
            result=summary_result,
            parent_call_id=trace_parent_call_id,
        ):
            native_compaction: NativeCompactionRecord | None = None
            spec = get_model_spec(request.model)
            if spec is not None and spec.native_compaction == "responses_compact":
                native_compaction = await self._native_compaction(
                    request=request,
                    old_msgs=old_msgs,
                    material_sink=summary_material if root_source is not None else None,
                )
                summary_text = (
                    f"{request.model} compacted the earlier conversation natively; another model receives only "
                    "the references and recent user messages below."
                )
                summary_result["native_compaction"] = True
            else:
                summary_text = await self._resolve_summary_text(
                    request=request,
                    old_msgs=old_msgs,
                    existing_covered_count=existing_covered_count,
                    target_covered_count=target_covered_count,
                    target_covered_seq=target_covered_seq,
                    existing_checkpoint=existing_checkpoint,
                    material_sink=summary_material if root_source is not None else None,
                )
            summary_result["summary_chars"] = len(summary_text)
        if not summary_text.strip():
            raise RuntimeError("Conversation history compaction produced an empty summary")

        # A checkpoint past the target belongs to a superseded branch; only a
        # checkpoint inside the target contributes what it already carries.
        carried = existing_checkpoint if existing_covered_count <= target_covered_count else None
        newly_summarized = old_msgs[existing_covered_count if carried is not None else 0 :]
        checkpoint = self._build_checkpoint(
            summary_text=summary_text,
            covered_until_seq=target_covered_seq,
            summary_model=request.model,
            summarized_images=summarized_images_after(carried, old_msgs),
            references=summary_references_after(carried, newly_summarized),
            recent_user_messages=await self._recent_user_messages(carried, newly_summarized, model=request.model),
            native_compaction=native_compaction,
        )
        pruned_history = front + [conversation_summary_message(checkpoint)] + pinned_before + current_turn
        compacted_count = max(0, target_covered_count - existing_covered_count)

        checkpoint_written = False
        if can_persist:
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
                if root_source is not None:
                    from framework.services.conversation_service import ConversationService

                    outcome = await ConversationService.compare_and_set_root_memory_checkpoint_source(
                        conversation_id=conversation_id,
                        checkpoint=checkpoint.model_dump(),
                        expected_checkpoint=existing_checkpoint.model_dump() if existing_checkpoint else None,
                        issuer=root_source[0],
                        scope_partition_key=root_source[1],
                        covered_prefix=covered_prefix,
                        summary_material=summary_material,
                        compacted_count=compacted_count,
                        parent_call_id=parent_call_id,
                        root_call_id=root_call_id,
                        trigger_reason=trigger_reason,
                    )
                    if outcome != "checkpoint_written":
                        raise RuntimeError(f"Conversation history changed during compaction: {outcome}")
                    checkpoint_written = True
                else:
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
        emit_event = (checkpoint_written if can_persist else True) and root_source is None
        if conversation_id and compacted_count > 0 and emit_event and target_covered_seq_is_real:
            event_result: dict[str, Any] = {
                "compacted_count": compacted_count,
                "covered_until_seq": target_covered_seq,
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
                    covered_until_seq=target_covered_seq,
                    summary_text=summary_text,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    trigger_reason=trigger_reason,
                )
                event_result["recorded"] = True

        return pruned_history

    @classmethod
    def _current_turn_start(cls, body_msgs: list[dict[str, Any]]) -> int:
        """Index of the message the current turn starts at: the last real user input.

        System events (compaction summaries and markers included) replay as
        user-role messages but are not user input. ``-1`` when the body holds
        no user input.
        """
        for index in range(len(body_msgs) - 1, -1, -1):
            message = body_msgs[index]
            if normalize_role(message.get("role")) == "user" and not cls._is_system_event_message(message):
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
                or self._is_system_event_message(message)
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
            return await self._summarize_messages(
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
        return await self._summarize_messages(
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

    async def _summarize_messages(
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
                part["text"] if part.get("type") == "text" else image_placeholder_text(part) for part in content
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
