"""Cover the shared flag decoder and each visibility-suppression flag.

The suppression flags (``ui_hidden`` / ``hidden`` / ``injected``) are
written from multiple producers — Python ``True``, JSON ``true``,
string-coerced ``"True"`` / ``"TRUE"`` / ``"1"`` / ``"yes"``, and the
occasional integer ``1``. A narrow ``value is True or value == "true"``
check lets the upper-case / int / ``"yes"`` variants slip through as
visible and re-fire the unread blue-dot for messages that should stay
hidden. ``is_user_visible_part`` decodes the full matrix inline.
"""

from __future__ import annotations

from typing import Any

import pytest

from agentflow_core.database.base import is_user_visible_part


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("ui_hidden", value)
        for value in [
            True,
            1,
            "true",
            "True",
            "TRUE",
            "  true  ",
            "yes",
            "Yes",
            "YES",
            "1",
            " 1 ",
        ]
    ]
    + [("hidden", True), ("injected", True)],
)
def test_is_user_visible_part_suppresses_on_canonical_and_variant_truthy_values(flag: str, value: Any) -> None:
    """A user-message part with ``flag`` set to any truthy form must NOT be visible.

    Without the centralized decoder, ``int(1)`` / ``"True"`` / ``"yes"``
    producers slip through and bump ``last_message_at`` for a hidden part.
    """
    assert (
        is_user_visible_part(
            "user",
            parent_call_id=None,
            extra_metadata={flag: value},
        )
        is False
    )


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("ui_hidden", value)
        for value in [
            False,
            None,
            0,
            2,
            "",
            "false",
            "False",
            "FALSE",
            "no",
            "0",
            "off",
            "truthy",
            "yes_please",
            [],
            {},
            object(),
        ]
    ]
    + [("hidden", False), ("injected", False)],
)
def test_is_user_visible_part_stays_visible_for_falsy_and_unknown_flag_values(flag: str, value: Any) -> None:
    """An unrecognized / falsy ``flag`` value must NOT suppress a top-level user part.

    The supplemental ``"unrelated"`` key proves the predicate is keyed on the
    suppression-flag set, not on any non-empty extra_metadata.
    """
    assert (
        is_user_visible_part(
            "user",
            parent_call_id=None,
            extra_metadata={flag: value, "unrelated": "ignored"},
        )
        is True
    )


def test_is_user_visible_part_visible_for_top_level_user_message_without_suppression() -> None:
    assert (
        is_user_visible_part(
            "user",
            parent_call_id=None,
            extra_metadata={"unrelated": "value"},
        )
        is True
    )


def test_is_user_visible_part_handles_none_extra_metadata() -> None:
    """Direct attribute access in callers — no NPE on missing metadata."""
    assert (
        is_user_visible_part(
            "agent_text",
            parent_call_id=None,
            extra_metadata=None,
        )
        is True
    )


def test_is_user_visible_part_handles_empty_extra_metadata() -> None:
    assert (
        is_user_visible_part(
            "agent_text",
            parent_call_id=None,
            extra_metadata={},
        )
        is True
    )


def test_is_user_visible_part_excludes_sub_agent_scope() -> None:
    assert (
        is_user_visible_part(
            "agent_text",
            parent_call_id="parent_call_xyz",
            extra_metadata=None,
        )
        is False
    )


@pytest.mark.parametrize(
    "part_type",
    [
        "agent_reasoning",
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
        "system_event",
        None,
    ],
)
def test_is_user_visible_part_excludes_non_visible_part_types(part_type: str | None) -> None:
    assert is_user_visible_part(part_type, parent_call_id=None, extra_metadata=None) is False
