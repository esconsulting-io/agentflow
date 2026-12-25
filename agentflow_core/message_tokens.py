"""Count a replayed message without loading memory compaction and tool fitting."""

import json
from typing import Any

from agentflow_core.context.child_notice import render_child_notice_message
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.providers.reasoning import message_for_local_token_count
from agentflow_core.llm.reasoning import (
    ReasoningReplayScope,
    native_compaction_replays_to,
    reasoning_artifacts_replay_to,
)
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.model_requests.message_metadata import NATIVE_COMPACTION_KEY, REASONING_PROVENANCE_KEY
from agentflow_core.vision.image_parts import (
    IMAGE_TOKEN_ESTIMATE,
    count_attachment_images,
    without_attachment_images,
)

_REASONING_MESSAGE_KEYS = (
    "thinking_blocks",
    "reasoning_items",
    "reasoning_details",
    "reasoning_content",
    REASONING_PROVENANCE_KEY,
)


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
    """Fence persisted replay before using the provider-owned count projection.

    Encrypted Responses items use their billed token count separately; their
    ciphertext must not also enter the local text estimate.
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
    counted = {key: value for key, value in message.items() if key not in _REASONING_MESSAGE_KEYS}
    if kind == "signed_block" and "thinking_blocks" in message:
        counted["thinking_blocks"] = message["thinking_blocks"]
    elif kind == "plaintext" and "reasoning_content" in message:
        counted["reasoning_content"] = message["reasoning_content"]
    return message_for_local_token_count(counted, replay_scope.model) if replay_scope is not None else counted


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
        count_local_tokens(
            model=model,
            messages=[
                without_attachment_images(_message_for_token_count(message, replay_scope)) for message in messages
            ],
        )
        + IMAGE_TOKEN_ESTIMATE * count_attachment_images(messages)
        + sum(_encrypted_reasoning_billed_tokens(message, replay_scope) for message in messages)
    )
