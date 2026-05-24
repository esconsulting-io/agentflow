"""User resolution tools — name/email to Syncly userId."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.utils.graphql_helper import execute_graphql

MAX_USER_RESOLVE_INPUTS = 25
MAX_USER_RESOLVE_NAME_CHARS = 200

UserResolveName = Annotated[str, Field(min_length=1, max_length=MAX_USER_RESOLVE_NAME_CHARS)]
UserResolveNames = Annotated[list[UserResolveName], Field(min_length=1, max_length=MAX_USER_RESOLVE_INPUTS)]

USERS_QUERY = """
query Users {
  users {
    userId
    email
    firstName
    lastName
  }
}
"""


async def fetch_users() -> list[dict[str, Any]]:
    """Fetch all tenant users via GraphQL."""
    data = await execute_graphql("Users", USERS_QUERY, {}, tool_name="resolve_users")
    users = data.get("users", [])
    return [u for u in users if isinstance(u, dict) and u.get("userId")]


def match_users_by_name(
    names: list[str],
    users: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Match input names/emails against a user list.

    Returns (resolved, unresolved) where each resolved entry contains
    the original input plus the matched user's userId, email, firstName,
    lastName.
    """
    email_map: dict[str, dict[str, Any]] = {}
    full_name_index: dict[str, list[dict[str, Any]]] = {}
    first_name_index: dict[str, list[dict[str, Any]]] = {}
    last_name_index: dict[str, list[dict[str, Any]]] = {}

    for u in users:
        email = (u.get("email") or "").lower()
        first = (u.get("firstName") or "").strip()
        last = (u.get("lastName") or "").strip()

        if email:
            email_map[email] = u
        full = f"{first} {last}".strip().lower()
        if full:
            full_name_index.setdefault(full, []).append(u)
        if first:
            first_name_index.setdefault(first.lower(), []).append(u)
        if last:
            last_name_index.setdefault(last.lower(), []).append(u)

    resolved: list[dict[str, Any]] = []
    unresolved: list[str] = []

    for name in names:
        lookup_key = name.strip().lower()
        if not lookup_key:
            continue

        match = email_map.get(lookup_key)

        if not match:
            full_name_matches = full_name_index.get(lookup_key, [])
            if len(full_name_matches) == 1:
                match = full_name_matches[0]

        if not match:
            first_matches = first_name_index.get(lookup_key, [])
            last_matches = last_name_index.get(lookup_key, [])
            candidates = first_matches or last_matches
            if len(candidates) == 1:
                match = candidates[0]

        if match:
            resolved.append(
                {
                    "input": name,
                    "userId": match["userId"],
                    "email": match.get("email"),
                    "firstName": match.get("firstName"),
                    "lastName": match.get("lastName"),
                }
            )
        else:
            unresolved.append(name)

    return resolved, unresolved


@depends_on_client("graphql")
@tool(
    name="resolve_users",
    label="Resolve Users",
    description=(
        "Resolve user names or emails to Syncly user IDs. "
        "Use this when you need a userId for task assignment, meeting scheduling, "
        "or any operation that requires a Syncly user identifier."
    ),
    tags=["users", "lookup", "graphql"],
    group="Users",
    icon="user",
)
async def resolve_users(names: UserResolveNames) -> dict[str, Any]:
    """
    Resolve names or emails to Syncly users.

    Args:
        names: List of names or emails to resolve (e.g. ["Shane Zarechian", "justin@syncly.com"]).
    """
    if not isinstance(names, list) or not names:
        raise ToolError(
            "names is required.",
            tool_name="resolve_users",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if len(names) > MAX_USER_RESOLVE_INPUTS:
        raise ToolError(
            f"names cannot include more than {MAX_USER_RESOLVE_INPUTS} entries.",
            tool_name="resolve_users",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    validated_names: list[str] = []
    seen_names: set[str] = set()
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise ToolError(
                "names cannot contain empty values.",
                tool_name="resolve_users",
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        candidate = name.strip()
        if len(candidate) > MAX_USER_RESOLVE_NAME_CHARS:
            raise ToolError(
                f"names entries cannot exceed {MAX_USER_RESOLVE_NAME_CHARS} characters.",
                tool_name="resolve_users",
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        duplicate_key = candidate.lower()
        if duplicate_key in seen_names:
            raise ToolError(
                f"names contains duplicate value `{candidate}`.",
                tool_name="resolve_users",
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        seen_names.add(duplicate_key)
        validated_names.append(candidate)

    if not validated_names:
        raise ToolError(
            "names must include at least one non-empty name or email.",
            tool_name="resolve_users",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    users = await fetch_users()
    resolved, unresolved = match_users_by_name(validated_names, users)
    return {"resolved": resolved, "unresolved": unresolved}
