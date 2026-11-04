"""Bounded public counters shared by root and delegated LLM error persistence."""

from __future__ import annotations

from typing import Any

from framework.security.redaction import redact_value


def summarize_llm_stream_diagnostics(diagnostics: Any) -> list[dict[str, Any]]:
    """Keep recent failure counters, never arbitrary provider text or reasoning."""
    if not isinstance(diagnostics, list):
        return []
    fields_by_section = {
        "prepare_model_stream": {
            "effective_model",
            "reasoning_effort",
            "uses_previous_response_id",
            "max_output_tokens",
            "usage_event_key",
        },
        "stream_model_response": {
            "responses_terminal_event",
            "responses_event_count",
            "responses_response_id",
            "responses_terminal_status",
            "responses_terminal_incomplete_reason",
            "responses_terminal_output_present",
            "responses_terminal_usage_present",
            "responses_visible_output_empty",
            "responses_reasoning_only_output",
            "responses_public_text_chunk_count",
            "responses_reasoning_chunk_count",
            "responses_tool_call_count",
            "responses_terminal_output_item_count",
            "responses_terminal_message_item_count",
            "responses_terminal_public_text_characters",
            "responses_terminal_refusal_characters",
            "responses_terminal_function_item_count",
            "responses_terminal_reasoning_item_count",
            "responses_terminal_compaction_item_count",
            "responses_terminal_input_tokens",
            "responses_terminal_output_tokens",
            "responses_terminal_total_tokens",
            "responses_terminal_reasoning_tokens",
            "provider_chunk_count",
            "emitted_chunk_count",
            "output_chunk_count",
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "total_tokens",
            "content_characters",
            "reasoning_characters",
            "tool_call_count",
            "finish_reason",
        },
    }
    summary = []
    for attempt in diagnostics[-4:]:
        if not isinstance(attempt, dict):
            continue
        record = {
            key: value
            for key, value in attempt.items()
            if key in {"turn", "content_characters", "reasoning_characters", "tool_call_count", "finish_reason"}
            and isinstance(value, (str, int, bool))
        }
        for section, fields in fields_by_section.items():
            values = attempt.get(section)
            if isinstance(values, dict):
                record[section] = {
                    key: value for key, value in values.items() if key in fields and isinstance(value, (str, int, bool))
                }
        if record:
            summary.append(record)
    return redact_value(summary, max_depth=4, max_items=64, max_string=512)
