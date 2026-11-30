"""Provider reasoning controls, signed replay and streaming projection."""

from copy import deepcopy
from typing import Any

from framework.llm.model_registry import ModelSpec, get_model_spec
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.providers.errors import ProviderTransportError
from framework.llm.reasoning import (
    REASONING_BUDGET_TOKENS,
    ReasoningBudgetTooLargeError,
    ReasoningDecision,
    encode_openrouter_reasoning,
    encode_openrouter_reasoning_visibility,
)
from framework.llm.utils import extract_provider

OPENROUTER_REASONING_TYPES = frozenset({"reasoning.text", "reasoning.summary", "reasoning.encrypted"})
_REPLAY_TEXT_FIELDS = {
    "thinking": "thinking",
    "redacted_thinking": "data",
    "reasoning.text": "text",
    "reasoning.summary": "summary",
    "reasoning.encrypted": "data",
}


def apply_chat_reasoning_parameters(
    parameters: dict[str, Any],
    *,
    model: str,
    spec: ModelSpec | None,
    decision: ReasoningDecision,
    include_reasoning: bool | None,
    show_reasoning: bool | None,
) -> None:
    """Encode the resolved decision on the same request that admission and transport will see."""
    max_tokens = parameters.get("max_completion_tokens", parameters.get("max_tokens"))
    response_format = parameters.get("response_format")
    thinking_budget: int | None = None
    if spec is not None and spec.thinking_mechanism == "budget":
        # Budgeted Anthropic thinking needs a strict fit check. Adaptive
        # thinking has no budget_tokens; do not ask LiteLLM to infer the
        # mechanism from its mutable model map.
        if decision.config.mode == "budget":
            thinking_budget = decision.config.reasoning_budget_tokens
        elif decision.effective_effort is not None:
            thinking_budget = REASONING_BUDGET_TOKENS[decision.effective_effort]
    elif spec is not None and spec.provider == OPENROUTER_PROVIDER_ID and decision.config.mode == "budget":
        thinking_budget = decision.config.reasoning_budget_tokens
    if thinking_budget is not None and max_tokens is not None and max_tokens <= thinking_budget:
        raise ReasoningBudgetTooLargeError(
            f"max_tokens={max_tokens} must exceed reasoning budget {thinking_budget} for model '{model}'"
        )
    # ``thinking.display`` is visibility only: the persisted showReasoning
    # preference picks summarized or omitted thinking text on Claude routes
    # that take the summary control, without changing whether or how hard
    # the model reasons. It rides on a thinking object the decision already
    # sends.
    anthropic_thinking_display: dict[str, str] = (
        {"display": "summarized" if show_reasoning else "omitted"}
        if show_reasoning is not None
        and spec is not None
        and spec.reasoning_artifact == "signed_block"
        and spec.reasoning_display == "summary"
        else {}
    )

    # The resolver is the only semantic owner. OpenRouter receives its
    # unified object; existing direct-provider adapters retain their
    # legacy field only after the same decision has accepted the intent.
    if spec is not None and spec.provider == OPENROUTER_PROVIDER_ID:
        openrouter_reasoning = encode_openrouter_reasoning(decision, spec)
        openrouter_reasoning.update(encode_openrouter_reasoning_visibility(include_reasoning, spec))
        if openrouter_reasoning:
            parameters["reasoning"] = openrouter_reasoning
    elif spec is not None and spec.provider == "anthropic" and spec.thinking_mechanism == "adaptive":
        if decision.config.mode == "disabled":
            parameters["thinking"] = {"type": "disabled"}
        elif decision.effective_effort is not None:
            parameters["thinking"] = {"type": "adaptive", **anthropic_thinking_display}
            parameters["output_config"] = {"effort": decision.effective_effort}
        if response_format is not None and response_format.get("type") == "json_schema":
            parameters.pop("response_format")
            parameters.setdefault("output_config", {})["format"] = {
                "type": "json_schema",
                "schema": response_format["json_schema"]["schema"],
            }
    elif thinking_budget is not None and (decision.config.mode == "budget" or anthropic_thinking_display):
        # Anthropic/Bedrock is the one direct provider with a native token
        # budget; send the caller's exact budget instead of rounding it
        # into an effort bucket. An effort's mapped budget goes out the
        # same way when a display preference must ride on it.
        parameters["thinking"] = {
            "type": "enabled",
            "budget_tokens": thinking_budget,
            **anthropic_thinking_display,
        }
    elif decision.dispatch_effort is not None:
        parameters["reasoning_effort"] = decision.dispatch_effort

    if (
        spec is not None
        and spec.provider == "openai"
        and spec.reasoning is not None
        and spec.reasoning.state in {"supported", "mandatory"}
    ):
        # Reasoning models reject legacy max_tokens. Do not depend on
        # LiteLLM recognizing the model name to rename it or preserve the
        # reviewed reasoning control on a newly released model.
        if "max_tokens" in parameters:
            parameters["max_completion_tokens"] = parameters.pop("max_tokens")
        if "verbosity" in parameters:
            parameters.setdefault("extra_body", {})["verbosity"] = parameters.pop("verbosity")

    if spec is not None and spec.provider in {"openai", "google", "xai"} and "reasoning_effort" in parameters:
        # The reviewed capability owns reasoning support; LiteLLM's
        # downloaded model map can lag or be unavailable at startup.
        parameters["allowed_openai_params"] = ["reasoning_effort"]

    if spec is not None and spec.provider == "openai" and spec.transport == "responses":
        # LiteLLM bridges some Chat Completions requests for Responses
        # models (function tools with reasoning) to the Responses API,
        # whose default stores the response; no chat request is continued
        # from a stored response.
        parameters["store"] = False


def preserves_reasoning_content(message: dict[str, Any], model: str) -> bool:
    """Whether this model requires plaintext reasoning on its assistant tool-call turns."""
    spec = get_model_spec(model)
    return (
        spec is not None
        and spec.reasoning_artifact == "plaintext"
        and message.get("role") == "assistant"
        and bool(message.get("tool_calls"))
        and isinstance(message.get("reasoning_content"), str)
    )


def reasoning_replay_matches_model(message: dict[str, Any], model: str) -> bool:
    """A persisted/live replay sequence belongs only to its exact reviewed model route."""
    provider = extract_provider(model, default=None)
    provenance = message.get("reasoning_provenance")
    return (
        (provider in {"anthropic", "openrouter"} or (provider == "bedrock" and "anthropic.claude" in model))
        and isinstance(provenance, dict)
        and provenance.get("model") == model
    )


def message_for_local_token_count(message: dict[str, Any], model: str) -> dict[str, Any]:
    """Render replay data as countable text, not ignored SDK sidecars. This remains a local estimate."""
    provider = extract_provider(model, default=None)
    reasoning: list[dict[str, str]] = []
    blocks = message.get("thinking_blocks")
    if provider == "openrouter" and blocks is None:
        blocks = message.get("reasoning_details")  # Native caller input, before adapter projection.
    if provider in {"anthropic", "openrouter"} or (provider == "bedrock" and "anthropic.claude" in model):
        for block in blocks or []:
            if not isinstance(block, dict):
                raise ValueError("Reasoning replay blocks must be objects for local token counting")
            kind = block.get("type")
            field = _REPLAY_TEXT_FIELDS.get(kind) if isinstance(kind, str) else None
            if field is None:
                raise ValueError("Unsupported reasoning replay block for local token counting")
            value = block.get(field)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError("Reasoning replay text must be a string for local token counting")
                reasoning.append({"type": "text", "text": value})
    spec = get_model_spec(model)
    if spec is not None and spec.reasoning_artifact == "encrypted_item":
        payload = message.get("reasoning_items")
        if isinstance(payload, dict):
            for item in payload.get("items") or []:
                if isinstance(item, dict) and isinstance(item.get("encrypted_content"), str):
                    reasoning.append({"type": "text", "text": item["encrypted_content"]})
    if preserves_reasoning_content(message, model) and not reasoning:
        reasoning.append({"type": "text", "text": message["reasoning_content"]})
    counted = dict(message)
    for key in ("thinking_blocks", "reasoning_items", "reasoning_details", "reasoning_content"):
        counted.pop(key, None)
    if reasoning:
        content = message.get("content")
        if isinstance(content, list):
            parts = list(content)
        elif content in (None, ""):
            parts = []
        else:
            parts = [{"type": "text", "text": str(content)}]
        counted["content"] = parts + reasoning
    return counted


class OpenRouterReasoningDetails:
    """Reassemble logical text/summary blocks; encrypted blobs and signed boundaries stay discrete."""

    def __init__(self, blocks: list[dict[str, Any]] | None = None):
        self.blocks = [] if blocks is None else blocks

    def append(self, details: Any) -> None:
        if not isinstance(details, list) or any(
            not isinstance(detail, dict) or detail.get("type") not in OPENROUTER_REASONING_TYPES for detail in details
        ):
            raise ProviderTransportError("OpenRouter returned malformed reasoning details")
        for detail in details:
            kind = detail["type"]
            for key in ("id", "format", "text", "summary", "signature", "data"):
                if detail.get(key) is not None and not isinstance(detail[key], str):
                    raise ProviderTransportError(f"OpenRouter reasoning {key} must be a string")
            if detail.get("index") is not None and (type(detail["index"]) is not int or detail["index"] < 0):
                raise ProviderTransportError("OpenRouter reasoning index must be a non-negative integer")
            if kind == "reasoning.encrypted" and not isinstance(detail.get("data"), str):
                raise ProviderTransportError("OpenRouter encrypted reasoning must include opaque data")
            field = "text" if kind == "reasoning.text" else "summary" if kind == "reasoning.summary" else None
            last = self.blocks[-1] if self.blocks else None
            # Explicit IDs/indices separate blocks even when a provider omits a signature until later.
            if (
                field is not None
                and last is not None
                and last["type"] == kind
                and not last.get("signature")
                and all(
                    key == field or value is None or last.get(key) is None or last[key] == value
                    for key, value in detail.items()
                )
            ):
                last[field] = (last.get(field) or "") + (detail.get(field) or "")
                for key, value in detail.items():
                    if key != field and value is not None and last.get(key) is None:
                        last[key] = deepcopy(value)
            else:
                self.blocks.append(deepcopy(detail))


def fold_thinking_delta(
    delta_blocks: Any,
    *,
    pending_text: list[str],
    buffer: list[dict[str, Any]],
) -> None:
    """Fold provider-native fragments into the replay sequence carried by the framework chat contract.

    LiteLLM surfaces ``thinking_blocks`` on chat-completion deltas as
    partial frames: text-only entries during the thinking window, then a
    signature-bearing entry at the end. Anthropic requires the final
    combined ``{thinking, signature}`` block when replayed on a
    continuation turn that carries ``tool_use``, so we assemble frames
    eagerly rather than keeping raw deltas around.

    Mirrors ``ChunkProcessor.get_combined_thinking_content`` in LiteLLM
    (streaming_chunk_builder_utils.py) but runs inline on each delta so
    the caller doesn't need to buffer every chunk.

    Callers pass mutable ``pending_text`` and ``buffer`` lists; the
    function mutates both. ``pending_text`` holds accumulated text that
    has not yet received a signature and is cleared on flush / redacted
    frame. Partial blocks left in ``pending_text`` when the stream ends
    are dropped (no valid signature to pair with).
    """
    if not delta_blocks:
        return
    for raw_block in delta_blocks:
        if isinstance(raw_block, dict):
            block = raw_block
        elif hasattr(raw_block, "model_dump"):
            block = raw_block.model_dump()
        else:
            continue
        block_type = block.get("type")
        if block_type in OPENROUTER_REASONING_TYPES:
            OpenRouterReasoningDetails(buffer).append([block])
        elif block_type == "redacted_thinking":
            pending_text.clear()
            data = block.get("data")
            if data:
                buffer.append({"type": "redacted_thinking", "data": data})
        elif block_type == "thinking":
            text = block.get("thinking")
            if text:
                pending_text.append(text)
            signature = block.get("signature")
            if signature:
                buffer.append(
                    {
                        "type": "thinking",
                        "thinking": "".join(pending_text),
                        "signature": signature,
                    }
                )
                pending_text.clear()
