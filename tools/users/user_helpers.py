"""Shared user lookup helpers retained for bundled meeting tools."""

from __future__ import annotations

from typing import Any

from framework.utils.graphql_helper import execute_graphql

MAX_AMBIGUOUS_USER_CANDIDATES = 5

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
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Match input names/emails against a user list.

    Returns (resolved, ambiguous, unresolved). Each resolved entry contains
    the original input plus the matched user's userId, email, firstName,
    lastName. Ambiguous entries contain the original input and capped
    candidate summaries so callers can ask the user to choose.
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
    ambiguous: list[dict[str, Any]] = []
    unresolved: list[str] = []

    for name in names:
        lookup_key = name.strip().lower()
        if not lookup_key:
            continue

        match = email_map.get(lookup_key)
        candidates: list[dict[str, Any]] = []

        if not match:
            full_name_matches = full_name_index.get(lookup_key, [])
            if len(full_name_matches) == 1:
                match = full_name_matches[0]
            elif len(full_name_matches) > 1:
                candidates = full_name_matches

        if not match and not candidates:
            first_matches = first_name_index.get(lookup_key, [])
            last_matches = last_name_index.get(lookup_key, [])
            candidate_by_user_id = {
                candidate["userId"]: candidate
                for candidate in [*first_matches, *last_matches]
                if candidate.get("userId")
            }
            candidates = list(candidate_by_user_id.values())
            if len(candidates) == 1:
                match = candidates[0]
                candidates = []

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
        elif candidates:
            ambiguous.append(
                {
                    "input": name,
                    "candidates": [
                        {
                            "user_id": candidate["userId"],
                            "email": candidate.get("email"),
                            "first_name": candidate.get("firstName"),
                            "last_name": candidate.get("lastName"),
                        }
                        for candidate in candidates[:MAX_AMBIGUOUS_USER_CANDIDATES]
                    ],
                }
            )
        else:
            unresolved.append(name)

    return resolved, ambiguous, unresolved
