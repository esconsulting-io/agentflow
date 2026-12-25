"""Assembly of the tool calls a model streams as OpenAI-style deltas."""

from __future__ import annotations

from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


class StreamedToolCallsMixin:
    """Mixin accumulating streamed tool-call deltas and completing the calls when the stream ends."""

    def _process_tool_call_deltas(
        self,
        tool_call_deltas,
        tool_calls_buffer: dict[str, dict],
        *,
        argument_completion: dict[str, bool] | None = None,
    ) -> list[str]:
        """Accumulate OpenAI-style streaming tool-call deltas into ``tool_calls_buffer``."""
        if not tool_call_deltas:
            return []
        updated_buffer_keys: list[str] = []
        for delta in tool_call_deltas:
            try:
                # Some fragments omit the call id but still carry a stable
                # index. Key by index first so interleaved multi-tool streams
                # cannot append arguments to whichever call happened to arrive
                # most recently.
                delta_index = getattr(delta, "index", None)
                delta_id = getattr(delta, "id", None)
                if delta_index is not None:
                    buffer_key = f"index:{delta_index}"
                elif delta_id:
                    buffer_key = f"id:{delta_id}"
                else:
                    continue
                if buffer_key not in updated_buffer_keys:
                    updated_buffer_keys.append(buffer_key)
                complete = getattr(delta, "arguments_complete", None)
                if argument_completion is not None and isinstance(complete, bool):
                    argument_completion[buffer_key] = complete

                if buffer_key not in tool_calls_buffer:
                    tool_calls_buffer[buffer_key] = {
                        "id": delta_id or "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    }
                elif delta_id:
                    tool_calls_buffer[buffer_key]["id"] = delta_id
                provider_fields = getattr(delta, "provider_specific_fields", None)
                if isinstance(provider_fields, dict) and provider_fields:
                    tool_calls_buffer[buffer_key].setdefault("provider_specific_fields", {}).update(provider_fields)

                if delta.function:
                    # The function name is sent whole, not as fragments. OpenAI
                    # delivers it once on the opening delta; some bridges resend
                    # the full name on every delta. Assigning (not appending)
                    # keeps both correct — appending double-builds the name
                    # (``search_web`` -> ``search_websearch_web``). Arguments,
                    # by contrast, legitimately stream as fragments and must
                    # accumulate.
                    if delta.function.name:
                        tool_calls_buffer[buffer_key]["function"]["name"] = delta.function.name
                    if delta.function.arguments:
                        tool_calls_buffer[buffer_key]["function"]["arguments"] += delta.function.arguments

            except (ValueError, TypeError, KeyError) as e:
                runtime_events.log_agent_tool_delta_processing_failed(logger, redact_text(str(e), max_chars=500))
                continue
        return updated_buffer_keys

    @staticmethod
    def _completed_tool_calls(tool_calls_buffer: dict[str, dict]) -> list[dict]:
        """The named calls of a completed stream, each with its full JSON arguments text.

        A call that streamed no argument bytes takes no arguments, so its arguments are ``{}``: Anthropic streams
        one empty ``input_json_delta`` for it and Bedrock Converse may stream no ``toolUse`` input at all. Any
        other arguments text stays as streamed and is parsed strictly at dispatch.
        """
        calls = [tc for tc in tool_calls_buffer.values() if tc.get("id") and tc.get("function", {}).get("name")]
        for call in calls:
            if call["function"]["arguments"] == "":
                call["function"]["arguments"] = "{}"
        return calls
