from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from tools.users import user_tools

pytestmark = [pytest.mark.mock_only, pytest.mark.unit]


def test_match_users_by_name_resolves_email_full_name_and_unique_first_name() -> None:
    users = [
        {"userId": "u-1", "email": "alex@example.com", "firstName": "Alex", "lastName": "Smith"},
        {"userId": "u-2", "email": "jamie@example.com", "firstName": "Jamie", "lastName": "Rivera"},
        {"userId": "u-3", "email": "pat@example.com", "firstName": "Pat", "lastName": "Stone"},
    ]

    resolved, unresolved = user_tools.match_users_by_name(
        ["ALEX@EXAMPLE.COM", "Jamie Rivera", "Pat"],
        users,
    )

    assert unresolved == []
    assert resolved == [
        {
            "input": "ALEX@EXAMPLE.COM",
            "userId": "u-1",
            "email": "alex@example.com",
            "firstName": "Alex",
            "lastName": "Smith",
        },
        {
            "input": "Jamie Rivera",
            "userId": "u-2",
            "email": "jamie@example.com",
            "firstName": "Jamie",
            "lastName": "Rivera",
        },
        {
            "input": "Pat",
            "userId": "u-3",
            "email": "pat@example.com",
            "firstName": "Pat",
            "lastName": "Stone",
        },
    ]


def test_match_users_by_name_unresolved_for_ambiguous_or_unknown_names() -> None:
    users = [
        {"userId": "u-1", "email": "alex.one@example.com", "firstName": "Alex", "lastName": "Smith"},
        {"userId": "u-2", "email": "alex.two@example.com", "firstName": "Alex", "lastName": "Jones"},
    ]

    resolved, unresolved = user_tools.match_users_by_name(
        ["Alex", "Unknown Person", "  "],
        users,
    )

    assert resolved == []
    assert unresolved == ["Alex", "Unknown Person"]


@pytest.mark.asyncio
async def test_fetch_users_filters_entries_without_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    execute_graphql_mock = AsyncMock(
        return_value={
            "users": [
                {"userId": "u-1", "email": "alex@example.com"},
                {"userId": "", "email": "missing-id@example.com"},
                {"email": "missing-id-2@example.com"},
                "not-a-dict",
            ]
        }
    )
    monkeypatch.setattr(user_tools, "execute_graphql", execute_graphql_mock)

    users = await user_tools.fetch_users()

    assert users == [{"userId": "u-1", "email": "alex@example.com"}]
    execute_graphql_mock.assert_awaited_once_with("Users", user_tools.USERS_QUERY, {}, tool_name="resolve_users")


@pytest.mark.asyncio
async def test_resolve_users_requires_names() -> None:
    with pytest.raises(ToolError, match="names is required"):
        await user_tools.resolve_users(names=[])


@pytest.mark.asyncio
async def test_resolve_users_returns_resolved_and_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_users_mock = AsyncMock(
        return_value=[
            {"userId": "u-1", "email": "alex@example.com", "firstName": "Alex", "lastName": "Smith"},
            {"userId": "u-2", "email": "jamie@example.com", "firstName": "Jamie", "lastName": "Rivera"},
        ]
    )
    monkeypatch.setattr(user_tools, "fetch_users", fetch_users_mock)

    result = await user_tools.resolve_users(names=["Alex Smith", "missing@example.com"])

    assert result == {
        "resolved": [
            {
                "input": "Alex Smith",
                "userId": "u-1",
                "email": "alex@example.com",
                "firstName": "Alex",
                "lastName": "Smith",
            }
        ],
        "unresolved": ["missing@example.com"],
    }
    fetch_users_mock.assert_awaited_once()
