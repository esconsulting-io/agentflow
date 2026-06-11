"""Unit tests for ``framework.prompts.utils`` pure formatting helpers."""

import pytest

from framework.prompts import utils as prompt_utils
from framework.prompts.utils import (
    ARTIFACT_PLACEHOLDER,
    format_conversation_history,
    sanitize_assistant_artifacts,
)

pytestmark = pytest.mark.unit

# Public-text tool-call protocol leak shape: target plus JSON payload marker.
PROTOCOL_LEAK = 'to=get_email leaked-protocol-fragment json {"email_id":"bf93c464-9241-4f0e-4ba'


# ---------------------------------------------------------------------------
# format_conversation_history
# ---------------------------------------------------------------------------


def test_format_conversation_history_empty_returns_empty_string():
    assert format_conversation_history([]) == ""


def test_format_conversation_history_basic_roles():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "system", "content": "be terse"},
    ]
    out = format_conversation_history(msgs)
    assert "User: hi" in out
    assert "Assistant: hello" in out
    assert "[System]: be terse" in out


def test_format_conversation_history_takes_tail_when_over_limit():
    # With max_messages=3 and 5 messages, only the last 3 should appear.
    msgs = [{"role": "user", "content": f"msg{i}"} for i in range(5)]
    out = format_conversation_history(msgs, max_messages=3)
    assert "msg0" not in out
    assert "msg1" not in out
    assert "msg2" in out
    assert "msg3" in out
    assert "msg4" in out


def test_format_conversation_history_tool_role_includes_tool_name():
    msgs = [{"role": "tool", "name": "search_meetings", "content": "result"}]
    out = format_conversation_history(msgs)
    assert "[Tool search_meetings]" in out
    assert "result" in out


def test_format_conversation_history_unknown_role_uses_role_as_prefix():
    msgs = [{"role": "developer", "content": "hint"}]
    out = format_conversation_history(msgs)
    assert "developer: hint" in out


def test_format_conversation_history_truncates_long_content():
    long = "x" * 600
    msgs = [{"role": "user", "content": long}]
    out = format_conversation_history(msgs)
    # 500-char cap + "..." suffix
    assert out.endswith("...")
    assert len(out) < 600


def test_format_conversation_history_flattens_multipart_content():
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "first"},
                {"type": "image_url", "image_url": {"url": "..."}},
                {"type": "text", "text": "second"},
            ],
        }
    ]
    out = format_conversation_history(msgs)
    assert "first" in out
    assert "second" in out


def test_format_conversation_history_handles_string_parts_in_list():
    # Some call sites pass a plain list of strings rather than content parts.
    msgs = [{"role": "user", "content": ["chunk1", "chunk2"]}]
    out = format_conversation_history(msgs)
    assert "chunk1" in out
    assert "chunk2" in out


def test_format_conversation_history_missing_role_uses_unknown():
    msgs = [{"content": "orphan"}]
    out = format_conversation_history(msgs)
    assert "unknown: orphan" in out


def test_format_conversation_history_renders_tool_call_descriptor():
    msgs = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_email", "arguments": '{"email_id": "abc"}'},
                }
            ],
        }
    ]
    out = format_conversation_history(msgs)
    assert out == '[assistant invoked tool "get_email" — arguments omitted]'
    # No bare "Assistant: " line and no raw arguments to imitate.
    assert "Assistant:" not in out
    assert "email_id" not in out


def test_format_conversation_history_renders_text_alongside_tool_calls():
    msgs = [
        {
            "role": "assistant",
            "content": "Let me look that up.",
            "tool_calls": [{"function": {"name": "search_web", "arguments": "{}"}}],
        }
    ]
    out = format_conversation_history(msgs)
    assert '[assistant invoked tool "search_web" — arguments omitted]' in out
    assert "Assistant: Let me look that up." in out


def test_format_conversation_history_sanitizes_assistant_artifacts():
    msgs = [{"role": "assistant", "content": f"Here is the email. {PROTOCOL_LEAK}"}]
    out = format_conversation_history(msgs)
    assert out == f"Assistant: Here is the email. {ARTIFACT_PLACEHOLDER}"


def test_format_conversation_history_leaves_user_content_verbatim():
    # User-authored text is never scrubbed, even when it quotes the artifact.
    msgs = [{"role": "user", "content": f"Why did you output {PROTOCOL_LEAK}?"}]
    out = format_conversation_history(msgs)
    assert PROTOCOL_LEAK in out
    assert ARTIFACT_PLACEHOLDER not in out


# ---------------------------------------------------------------------------
# sanitize_assistant_artifacts
# ---------------------------------------------------------------------------


def test_sanitize_scrubs_protocol_artifact():
    text = f"Here is the summary you asked for. {PROTOCOL_LEAK}"
    out = sanitize_assistant_artifacts(text)
    assert out == f"Here is the summary you asked for. {ARTIFACT_PLACEHOLDER}"


def test_sanitize_logs_scrubbed_artifact_without_raw_text(monkeypatch):
    records: list[tuple[str, dict]] = []

    class _Logger:
        def warning(self, message: str, **kwargs):
            records.append((message, kwargs))

    monkeypatch.setattr(prompt_utils, "logger", _Logger())

    text = f"Here is the summary you asked for. {PROTOCOL_LEAK}"
    out = sanitize_assistant_artifacts(text)

    assert out == f"Here is the summary you asked for. {ARTIFACT_PLACEHOLDER}"
    assert len(records) == 1
    message, kwargs = records[0]
    assert message == "Scrubbed leaked tool-call artifacts from assistant text"
    assert kwargs["event"] == "prompt.sanitize.assistant_artifacts_scrubbed"
    assert kwargs["data"] == {
        "scrubbed_spans": 1,
        "original_chars": len(text),
        "sanitized_chars": len(out),
    }
    assert PROTOCOL_LEAK not in repr(kwargs)


def test_sanitize_scrubs_balanced_payload_and_keeps_surrounding_prose():
    text = 'I will check.\nto=search_web json {"query": "weather"} and reply shortly.'
    out = sanitize_assistant_artifacts(text)
    assert out == f"I will check.\n{ARTIFACT_PLACEHOLDER} and reply shortly."


def test_sanitize_scrubs_channel_prefixed_leak():
    text = 'commentary to=functions.get_email json {"id": 1}'
    assert sanitize_assistant_artifacts(text) == ARTIFACT_PLACEHOLDER


def test_sanitize_truncated_payload_consumes_only_its_line():
    text = f"First line.\n{PROTOCOL_LEAK}\nNext line survives."
    out = sanitize_assistant_artifacts(text)
    assert out == f"First line.\n{ARTIFACT_PLACEHOLDER}\nNext line survives."


def test_sanitize_unbalanced_payload_ignores_newline_beyond_scan_limit():
    text = 'to=search_web json {"query": "' + ("x" * 2_100) + "\nNext line is still payload-adjacent."
    assert sanitize_assistant_artifacts(text) == ARTIFACT_PLACEHOLDER


def test_sanitize_leaves_prose_with_lone_to_token():
    text = "Set the recipient to=alice@example.com and send it."
    assert sanitize_assistant_artifacts(text) == text


def test_sanitize_leaves_code_discussing_json():
    text = 'Use requests.post(url, json={"a": 1}) to call the API.'
    assert sanitize_assistant_artifacts(text) == text


def test_sanitize_requires_target_and_payload_proximity():
    text = "query param to=bob " + "x" * 150 + ' and the body is json {"a": 1}'
    assert sanitize_assistant_artifacts(text) == text


def test_sanitize_does_not_match_across_lines():
    text = 'I set to=billing in the form.\nThen I sent json {"amount": 5} separately.'
    assert sanitize_assistant_artifacts(text) == text


def test_sanitize_empty_and_clean_text_pass_through():
    assert sanitize_assistant_artifacts("") == ""
    clean = "Regular assistant prose about tools and JSON payloads."
    assert sanitize_assistant_artifacts(clean) == clean


def test_sanitize_does_not_log_on_clean_text(monkeypatch):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(prompt_utils.logger, "warning", lambda msg, **kwargs: calls.append((msg, kwargs)))

    sanitize_assistant_artifacts("Regular assistant prose about tools and JSON payloads.")

    assert calls == []
