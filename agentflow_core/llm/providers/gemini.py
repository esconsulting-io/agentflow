"""Gemini-only translation of LiteLLM's encoded function-call signatures."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from agentflow_core.llm.utils import extract_provider

if TYPE_CHECKING:
    from agentflow_core.llm.providers.chat import ChatOutput


def is_gemini_model(model: str) -> bool:
    provider = extract_provider(model, default=None)
    return provider == "gemini" or (provider == "vertex_ai" and model.split("/", 1)[1].startswith("gemini"))


def split_gemini_thought_signature(tool_call_id: str) -> tuple[str, str | None]:
    """Decode the established LiteLLM id carrier at the provider boundary."""
    if "__thought__" not in tool_call_id:
        return tool_call_id, None
    clean_id, signature = tool_call_id.split("__thought__", 1)
    return clean_id, signature or None


def decode_gemini_history_ids(messages: list[dict[str, Any]], *, target_model: str) -> None:
    """Decode old Gemini call IDs and their paired outputs on dispatch-local messages."""
    paired_ids: dict[str, str] = {}
    for message in messages:
        if message["role"] == "tool":
            output_id = message.get("tool_call_id")
            if isinstance(output_id, str) and output_id in paired_ids:
                message["tool_call_id"] = paired_ids[output_id]
            continue
        if message["role"] != "assistant":
            continue
        paired_ids.clear()
        provenance = message.get("reasoning_provenance")
        source = provenance.get("model") if isinstance(provenance, dict) else None
        if not is_gemini_model(source if isinstance(source, str) else target_model):
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for index, call in enumerate(calls):
            ident = call.get("id") if isinstance(call, dict) else None
            if not isinstance(ident, str):
                continue
            clean_id, signature = split_gemini_thought_signature(ident)
            if signature:
                if calls is message["tool_calls"]:
                    message["tool_calls"] = list(calls)
                fields = dict(call.get("provider_specific_fields") or {})
                fields.setdefault("thought_signature", signature)
                message["tool_calls"][index] = {**call, "id": clean_id, "provider_specific_fields": fields}
                paired_ids[ident] = clean_id


def normalize_litellm_gemini_output(output: "ChatOutput", model: str) -> "ChatOutput":
    """Decode only the Google transport's convention; other providers own opaque IDs.

    LiteLLM encodes Gemini thoughtSignature in IDs on both messages and deltas.
    The framework persists the small ID and explicit replay field, never the
    multi-KB signature as a call/event/job identity. Copy changed values only.
    """
    if not is_gemini_model(model):
        return output
    choices = []
    for choice in output.choices:
        updates = {}
        for field in ("message", "delta"):
            message = getattr(choice, field)
            if message is None or not message.tool_calls:
                continue
            calls = []
            for call in message.tool_calls:
                if isinstance(call.id, str) and "__thought__" in call.id:
                    call_id, signature = split_gemini_thought_signature(call.id)
                    if signature:
                        fields = dict(call.provider_specific_fields or {})
                        fields.setdefault("thought_signature", signature)
                        call = replace(call, id=call_id, provider_specific_fields=fields)
                calls.append(call)
            if any(old is not new for old, new in zip(message.tool_calls, calls, strict=True)):
                updates[field] = replace(message, tool_calls=calls)
        choices.append(replace(choice, **updates) if updates else choice)
    if any(old is not new for old, new in zip(output.choices, choices, strict=True)):
        return replace(output, choices=choices)
    return output


def tool_calls_without_thought_signatures(tool_calls: list[Any]) -> list[Any]:
    """Return tool_calls with Gemini ``thought_signature`` provider fields removed.

    Entries that carry a signature are copied — the originals are the same
    dicts held by the in-memory conversation history and the rebuild cache,
    and must keep their signatures for later Gemini requests. Returns the
    input list unchanged when nothing carries a signature.
    """
    cleaned: list[Any] = []
    changed = False
    for tool_call in tool_calls:
        provider_fields = tool_call.get("provider_specific_fields") if isinstance(tool_call, dict) else None
        if not isinstance(provider_fields, dict) or "thought_signature" not in provider_fields:
            cleaned.append(tool_call)
            continue
        stripped_fields = {key: value for key, value in provider_fields.items() if key != "thought_signature"}
        stripped_call = dict(tool_call)
        if stripped_fields:
            stripped_call["provider_specific_fields"] = stripped_fields
        else:
            del stripped_call["provider_specific_fields"]
        cleaned.append(stripped_call)
        changed = True
    return cleaned if changed else tool_calls
