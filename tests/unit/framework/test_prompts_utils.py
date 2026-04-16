"""Unit tests for ``framework.prompts.utils`` pure formatting helpers."""

import pytest

from framework.prompts.utils import (
    extract_text_from_content,
    format_conversation_history,
    truncate_text,
)

pytestmark = pytest.mark.unit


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


# ---------------------------------------------------------------------------
# truncate_text
# ---------------------------------------------------------------------------


def test_truncate_text_under_limit_returns_unchanged():
    assert truncate_text("short", max_length=20) == "short"


def test_truncate_text_exact_limit_returns_unchanged():
    assert truncate_text("x" * 10, max_length=10) == "x" * 10


def test_truncate_text_over_limit_appends_suffix():
    text = "x" * 100
    result = truncate_text(text, max_length=20)
    assert result.endswith("...")
    assert len(result) == 20


def test_truncate_text_custom_suffix():
    result = truncate_text("abcdefghij", max_length=7, suffix="[…]")
    assert result.endswith("[…]")
    assert len(result) == 7


# ---------------------------------------------------------------------------
# extract_text_from_content
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("inp", "expected"),
    [
        ("hello", "hello"),
        ("", ""),
        (None, ""),
    ],
)
def test_extract_text_from_content_primitives(inp, expected):
    assert extract_text_from_content(inp) == expected


def test_extract_text_from_content_falsy_non_strings_become_empty():
    # Numeric 0 and empty containers hit the ``if content else ""`` guard
    # — differentiates "empty signal" from "literal string '0'".
    assert extract_text_from_content(0) == ""
    assert extract_text_from_content(False) == ""


def test_extract_text_from_content_list_of_strings():
    assert extract_text_from_content(["a", "b"]) == "a b"


def test_extract_text_from_content_list_of_text_parts():
    assert extract_text_from_content([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "a b"


def test_extract_text_from_content_list_ignores_non_text_parts():
    content = [
        {"type": "text", "text": "hello"},
        {"type": "image_url", "image_url": {"url": "..."}},
        {"type": "text", "text": "world"},
    ]
    assert extract_text_from_content(content) == "hello world"


def test_extract_text_from_content_text_dict():
    assert extract_text_from_content({"type": "text", "text": "payload"}) == "payload"


def test_extract_text_from_content_unknown_dict_stringifies():
    result = extract_text_from_content({"foo": "bar"})
    # Accept any stringification that preserves the content signal.
    assert "foo" in result
    assert "bar" in result
