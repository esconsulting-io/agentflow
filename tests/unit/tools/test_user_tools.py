"""Pure-function unit tests for ``tools/users/user_tools.py`` helpers.

Everything tool-dispatch-level is covered in
``tests/component/tools/test_user_tools_real_invocation.py``. These tests
pin the match-by-name invariants that the dispatch-level tests rely on.
"""

from __future__ import annotations

import pytest

from tools.users import user_tools

pytestmark = [pytest.mark.unit]


def test_match_users_case_insensitive_email_and_full_name() -> None:
    users = [
        {"userId": "u-1", "email": "alex@example.com", "firstName": "Alex", "lastName": "Smith"},
    ]
    resolved, unresolved = user_tools.match_users_by_name(
        ["  ALEX@example.com  ", "alex smith"],
        users,
    )
    assert unresolved == []
    assert [r["userId"] for r in resolved] == ["u-1", "u-1"]


def test_match_users_ignores_blank_inputs() -> None:
    users = [
        {"userId": "u-1", "email": "alex@example.com", "firstName": "Alex", "lastName": "Smith"},
    ]
    resolved, unresolved = user_tools.match_users_by_name(
        ["", "   ", "alex@example.com"],
        users,
    )
    # Blank / whitespace-only inputs are silently skipped (neither resolved
    # nor unresolved). This is the contract the existing callers rely on.
    assert unresolved == []
    assert [r["input"] for r in resolved] == ["alex@example.com"]


def test_match_users_unique_last_name_resolves() -> None:
    users = [
        {"userId": "u-1", "email": "a@example.com", "firstName": "Alex", "lastName": "Smith"},
        {"userId": "u-2", "email": "b@example.com", "firstName": "Jamie", "lastName": "Rivera"},
    ]
    resolved, unresolved = user_tools.match_users_by_name(["Rivera"], users)
    assert unresolved == []
    assert len(resolved) == 1
    assert resolved[0]["userId"] == "u-2"
