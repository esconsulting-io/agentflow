"""Contract for the NUL replacement applied before model and tool output reaches Postgres."""

import pytest

from agentflow_core.database.nul_characters import replace_nul_characters


def test_replaces_every_nul_in_nested_strings_and_keys_and_keeps_other_values() -> None:
    """Fails if a nested NUL survives (Postgres rejects the write), is dropped, or a non-string value is altered."""
    value = {
        "cursor": "\x00",
        "k\x00": [{"deep": "a\x00\x00b"}, ("t\x00", 7)],
        "limit": 20,
        "ratio": 0.5,
        "strict": False,
        "missing": None,
    }

    assert replace_nul_characters(value) == (
        {
            "cursor": "\ufffd",
            "k\ufffd": [{"deep": "a\ufffd\ufffdb"}, ("t\ufffd", 7)],
            "limit": 20,
            "ratio": 0.5,
            "strict": False,
            "missing": None,
        },
        5,
    )

    with pytest.raises(ValueError, match="merge distinct object keys"):
        replace_nul_characters({"payload": {"key\x00": "first", "key\ufffd": "second"}})
