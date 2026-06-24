"""Pure-function unit tests for ``tools/users/user_tools.py`` helpers.

Everything tool-dispatch-level is covered in
``tests/component/tools/test_user_tools_real_invocation.py``. These tests
pin the match-by-name invariants that the dispatch-level tests rely on.
"""

from __future__ import annotations

import pytest

from framework.exceptions import ToolError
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


def test_match_users_duplicate_full_name_is_unresolved() -> None:
    users = [
        {"userId": "u-1", "email": "alex1@example.com", "firstName": "Alex", "lastName": "Smith"},
        {"userId": "u-2", "email": "alex2@example.com", "firstName": "Alex", "lastName": "Smith"},
    ]
    resolved, unresolved = user_tools.match_users_by_name(["Alex Smith"], users)
    assert resolved == []
    assert unresolved == ["Alex Smith"]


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


def test_resolve_users_schema_exposes_input_bounds() -> None:
    schema = user_tools.resolve_users.get().input_schema_openai
    names_schema = schema["properties"]["names"]
    assert names_schema["maxItems"] == user_tools.MAX_USER_RESOLVE_INPUTS
    assert names_schema["items"]["maxLength"] == user_tools.MAX_USER_RESOLVE_NAME_CHARS


@pytest.mark.asyncio
async def test_resolve_users_trims_lookup_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch_users():
        return [{"userId": "u-1", "email": "alex@example.com", "firstName": "Alex", "lastName": "Smith"}]

    monkeypatch.setattr(user_tools, "fetch_users", fake_fetch_users)

    result = await user_tools.resolve_users([" alex@example.com "])

    assert result == {
        "resolved": [
            {
                "input": "alex@example.com",
                "userId": "u-1",
                "email": "alex@example.com",
                "firstName": "Alex",
                "lastName": "Smith",
            }
        ],
        "unresolved": [],
    }


@pytest.mark.asyncio
async def test_resolve_users_rejects_blank_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch_users():
        raise AssertionError("User lookup should not run for invalid inputs")

    monkeypatch.setattr(user_tools, "fetch_users", fake_fetch_users)

    with pytest.raises(ToolError, match="empty values"):
        await user_tools.resolve_users(["   "])


@pytest.mark.asyncio
async def test_resolve_users_dedupes_equivalent_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch_users():
        return [
            {"userId": "u-1", "email": "andy@example.com", "firstName": "Andy", "lastName": "Bernard"},
            {"userId": "u-2", "email": "andrew@example.com", "firstName": "Andrew", "lastName": "Martin"},
        ]

    monkeypatch.setattr(user_tools, "fetch_users", fake_fetch_users)

    result = await user_tools.resolve_users(["Andy", "Andrew", "Andy ", "Andrew "])

    assert result["unresolved"] == []
    assert [(entry["input"], entry["userId"]) for entry in result["resolved"]] == [
        ("Andy", "u-1"),
        ("Andrew", "u-2"),
    ]


@pytest.mark.asyncio
async def test_resolve_users_rejects_too_many_names() -> None:
    with pytest.raises(ToolError, match="more than"):
        await user_tools.resolve_users([f"user-{i}" for i in range(user_tools.MAX_USER_RESOLVE_INPUTS + 1)])
