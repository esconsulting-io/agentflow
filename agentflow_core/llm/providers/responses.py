"""Translate framework messages and tools into Responses requests and project streamed function calls."""

import copy
from dataclasses import dataclass, field
import json
from typing import Any

from agentflow_core.context.message_roles import ACTIVE_TURN_RUNTIME_CONTEXT_KEY, SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY
from agentflow_core.llm.providers.chat import FunctionCall, ToolCall
from agentflow_core.llm.providers.errors import LLMProtocolError
from agentflow_core.model_requests.message_metadata import NATIVE_COMPACTION_KEY
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class ResponsesFunctionItem:
    index: int
    call_id: str | None = None
    item_id: str | None = None
    name: str | None = None
    parts: list[str] = field(default_factory=list)
    finalized: bool = False

    def bind_item(self, item_id: Any) -> None:
        if item_id is None:
            return
        if not isinstance(item_id, str) or not item_id or (self.item_id is not None and item_id != self.item_id):
            raise LLMProtocolError("Responses function item identity changed within its output index")
        self.item_id = item_id

    def start(self, item: dict) -> ToolCall:
        self.bind_item(item.get("id"))
        call_id = item.get("call_id", item.get("id"))
        name = item.get("name")
        arguments = item.get("arguments", "")
        if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
            raise LLMProtocolError("Responses function item requires a call ID and name")
        if self.call_id is not None or not isinstance(arguments, str):
            raise LLMProtocolError("Invalid or duplicate Responses function item")
        # Some bridges identify the call only after sending argument fragments.
        if arguments and self.parts and not "".join(self.parts).startswith(arguments):
            raise LLMProtocolError("Responses function item arguments disagree with earlier fragments")
        if self.name is not None and name != self.name:
            raise LLMProtocolError("Responses function name changed within its output item")
        self.call_id = call_id
        self.name = name
        if not self.parts and arguments:
            self.parts.append(arguments)
        return ToolCall(
            index=self.index,
            id=call_id,
            type="function",
            function=FunctionCall(name=name, arguments="".join(self.parts)),
            arguments_complete=self.finalized,
        )

    def append(self, delta: str) -> ToolCall | None:
        if self.finalized:
            raise LLMProtocolError("Responses function arguments continued after finalization")
        self.parts.append(delta)
        if self.call_id and delta:
            return ToolCall(index=self.index, function=FunctionCall(arguments=delta), arguments_complete=False)
        return None

    def finish(self, arguments: str, *, name: Any = None) -> ToolCall | None:
        if name is not None:
            if not isinstance(name, str) or not name or (self.name is not None and name != self.name):
                raise LLMProtocolError("Responses function name changed within its output item")
            self.name = name
        emitted = "".join(self.parts)
        if self.finalized or not arguments.startswith(emitted):
            raise LLMProtocolError("Final Responses function arguments disagree with streamed arguments")
        suffix = arguments[len(emitted) :]
        self.parts = [] if self.call_id else [arguments]
        self.finalized = True
        if self.call_id is None:
            return None
        return ToolCall(index=self.index, function=FunctionCall(arguments=suffix), arguments_complete=True)


# Identity-keyed cache for ``tools_to_responses_format``. Each entry is
# ``id(tools) -> (tools_ref, converted)``: the strong ``tools_ref`` keeps the
# key alive so its id can't be recycled, and the ``is tools`` check on hit
# guarantees we're looking at the same object not a coincidental id reuse.
# Soft FIFO at 32 entries covers every distinct tools list in-flight across
# concurrent agents in a process (steady state <10).
_TOOLS_TO_RESPONSES_CACHE: dict[int, tuple[list[dict], list[dict]]] = {}
_TOOLS_TO_RESPONSES_CACHE_MAX = 32


def _normalize_content_part_for_openai_responses(part: Any) -> Any:
    """Map chat-completion content parts to OpenAI Responses API shape."""
    if not isinstance(part, dict):
        return part

    part_type = part.get("type")
    if part_type == "text":
        return {"type": "input_text", "text": part.get("text", "")}

    if part_type == "image_url":
        image_url = part.get("image_url")
        detail = None
        if isinstance(image_url, dict):
            detail = image_url.get("detail")
            image_url = image_url.get("url")

        if not isinstance(image_url, str) or not image_url:
            return part

        normalized_part: dict[str, Any] = {"type": "input_image", "image_url": image_url}
        if detail in {"low", "high", "auto"}:
            normalized_part["detail"] = detail
        return normalized_part

    return part


def responses_input_content(content: Any, model_name: str | None) -> Any:
    """Normalize chat-completion content-part arrays for Responses API requests."""
    if not isinstance(model_name, str):
        return content

    if isinstance(content, dict):
        return [_normalize_content_part_for_openai_responses(content)]
    if isinstance(content, list):
        return [_normalize_content_part_for_openai_responses(part) for part in content]
    return content


def responses_tool_choice(choice: str | dict[str, Any]) -> str | dict[str, str]:
    """Responses uses a top-level name to select a function from its flattened tool definitions."""
    if isinstance(choice, str) and choice in {"auto", "none", "required"}:
        return choice
    if isinstance(choice, dict) and set(choice) == {"type", "function"} and choice["type"] == "function":
        function = choice["function"]
        if isinstance(function, dict) and set(function) == {"name"}:
            name = function["name"]
            if isinstance(name, str) and name and name == name.strip():
                return {"type": "function", "name": name}
    raise ValueError("tool_choice must be auto, none, required, or an exact named function choice")


def tools_to_responses_format(tools: list[dict]) -> list[dict]:
    """Convert chat-completions tool definitions to Responses API shape.

    ToolManager reuses its schema list across turns. The conversion cache
    returns a shared list that provider callers must treat as read-only.
    """
    cache = _TOOLS_TO_RESPONSES_CACHE
    key = id(tools)
    cached = cache.get(key)
    if cached is not None and cached[0] is tools:
        return cached[1]

    converted: list[dict] = []
    for tool in tools:
        func = tool.get("function")
        if func and isinstance(func, dict):
            converted.append(
                {
                    "type": "function",
                    "name": func["name"],
                    "description": func.get("description", ""),
                    "parameters": copy.deepcopy(func.get("parameters", {})),
                    # Responses otherwise attempts strict normalization, making optional fields required.
                    "strict": func.get("strict", False),
                }
            )
        else:
            converted.append(copy.deepcopy(tool))

    # key not in cache ⇒ genuine insert. If we're only refreshing a stale
    # entry (same id, different object), the size is already correct.
    if len(cache) >= _TOOLS_TO_RESPONSES_CACHE_MAX and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = (tools, converted)
    return converted


def _replayable_reasoning_by_anchor(msg: dict, model: str | None) -> dict[str | None, list[dict[str, Any]]]:
    """Group an assistant message's encrypted reasoning items by anchor.

    Returns ``next_call_id -> [reasoning input items]`` (``None`` anchor
    = the assistant message itself / start of turn). The dispatch fence has
    already removed items another model or provider account produced.
    """
    payload = msg.get("reasoning_items")
    if not isinstance(payload, dict):
        return {}
    if "model" in payload and payload["model"] != model:
        return {}
    grouped: dict[str | None, list[dict[str, Any]]] = {}
    for entry in payload.get("items") or []:
        if not isinstance(entry, dict):
            logger.warning(
                "Skipping malformed persisted reasoning item (not a dict)",
                event="llm.responses.reasoning_item_malformed",
            )
            continue
        item_id = entry.get("id")
        encrypted_content = entry.get("encrypted_content")
        if not isinstance(item_id, str) or not item_id or not isinstance(encrypted_content, str):
            logger.warning(
                "Skipping malformed persisted reasoning item (missing id/encrypted_content)",
                event="llm.responses.reasoning_item_incomplete",
            )
            continue
        summary = entry.get("summary")
        anchor = entry.get("next_call_id")
        grouped.setdefault(anchor if isinstance(anchor, str) else None, []).append(
            {
                "type": "reasoning",
                "id": item_id,
                "summary": summary if isinstance(summary, list) else [],
                "encrypted_content": encrypted_content,
            }
        )
    return grouped


def messages_to_responses_input(
    messages: list[dict],
    *,
    model: str | None = None,
) -> list[dict]:
    """Convert chat-completions messages to Responses API input items.

    Reasoning replay: assistant turns carry an optional
    ``reasoning_items`` payload (captured via
    ``include=["reasoning.encrypted_content"]`` and persisted per tool
    turn). Every authorized turn is replayed across user turns: the service's
    dispatch fence has removed artifacts from another model or provider account.
    Each reasoning item is inserted immediately
    before its original following item (anchor), which the Responses
    API enforces.

    Orphan repair: a ``function_call`` item with no matching
    ``function_call_output`` anywhere in the history is a provider 400.
    The persisted-history rebuilders already pair or strip these, so an
    unpaired call here means an in-memory history reached this function
    mid-interruption — synthesize a cancelled output rather than failing
    the whole conversation.
    """
    tool_output_call_ids: set[str] = set()
    for msg in messages:
        msg_role = msg.get("role")
        if msg_role == "tool":
            tool_call_id = msg.get("tool_call_id")
            if isinstance(tool_call_id, str) and tool_call_id.strip():
                tool_output_call_ids.add(tool_call_id)

    items: list[Any] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", "")

        if role in {"system", "developer"}:
            developer_item: dict[str, Any] = {
                "role": "developer",
                "content": responses_input_content(content, model),
            }
            # Carry internal prompt-cache sidecars onto the developer item so
            # the Anthropic helpers can read them after conversion; dispatch
            # strip passes remove them before the provider call on every path.
            offset = msg.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY)
            if offset is not None:
                developer_item[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] = offset
            if msg.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True:
                developer_item[ACTIVE_TURN_RUNTIME_CONTEXT_KEY] = True
            items.append(developer_item)
        elif role == "user" and NATIVE_COMPACTION_KEY in msg:
            # Replay the exact provider items; the current request owns its system prefix.
            items.extend(
                copy.deepcopy(item)
                for item in msg[NATIVE_COMPACTION_KEY]["items"]
                if item.get("role") not in ("system", "developer")
            )
        elif role == "user":
            items.append(
                {
                    "role": role,
                    "content": responses_input_content(content, model),
                }
            )
        elif role == "assistant":
            # Replay only when the turn emits at least one item of its
            # own — a reasoning item with nothing of its turn after it
            # trips the Responses API "required following item" check.
            replay_reasoning = bool((content is not None and content != "") or msg.get("tool_calls"))
            reasoning_by_anchor: dict[str | None, list[dict[str, Any]]] = (
                _replayable_reasoning_by_anchor(msg, model) if replay_reasoning else {}
            )
            items.extend(reasoning_by_anchor.pop(None, []))
            if content is not None and content != "":
                items.append(
                    {
                        "role": role,
                        "content": responses_input_content(content, model),
                    }
                )

            tool_calls = msg.get("tool_calls")
            if tool_calls:
                for tool_call in tool_calls:
                    function = tool_call.get("function")
                    call_id = tool_call.get("id")
                    if not isinstance(function, dict):
                        raise ValueError("Assistant tool_call missing function payload")
                    name = function.get("name")
                    if not isinstance(call_id, str) or not call_id.strip():
                        raise ValueError("Assistant tool_call missing required id")
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError("Assistant tool_call missing required function.name")
                    arguments = function.get("arguments", "")
                    items.extend(reasoning_by_anchor.pop(call_id, []))
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call_id,
                            "name": name,
                            "arguments": arguments,
                        }
                    )
                    if call_id not in tool_output_call_ids:
                        logger.warning(
                            f"Repairing unpaired function_call in Responses input: synthesizing cancelled "
                            f"output (call_id={call_id!r}, tool={name!r})",
                            event="llm.responses.function_call_repaired",
                        )
                        items.append(
                            {
                                "type": "function_call_output",
                                "call_id": call_id,
                                "output": json.dumps(
                                    {
                                        "status": "cancelled",
                                        "tool_call_id": call_id,
                                        "detail": "Tool execution was interrupted before producing output.",
                                    }
                                ),
                            }
                        )
            if reasoning_by_anchor:
                dropped = [r["id"] for anchored in reasoning_by_anchor.values() for r in anchored]
                logger.warning(
                    f"Dropping persisted reasoning items with no matching function_call anchor: {dropped}",
                    event="llm.responses.reasoning_items_dropped",
                )
        elif role == "tool":
            tool_call_id = msg.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                raise ValueError("Tool message missing required tool_call_id")
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": tool_call_id,
                    "output": content,
                }
            )
        else:
            raise ValueError(f"Unsupported message role for Responses API: {role!r}")
    return items
