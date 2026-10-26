"""Deterministic fixture account identifiers for eval live tools."""

from __future__ import annotations

import re
from typing import Any
import uuid

_NAMED_ACCOUNT_QUERY_MIN_LENGTH = 3

FIXTURE_ACCOUNT_NAMESPACE = uuid.UUID("a3f2c1d0-4e5b-6789-abcd-ef0123456789")

# Keep this list explicit. Only these eval tool paths have a production
# AccountId contract that requires the canonical UUID before schema validation.
FIXTURE_UUID_ACCOUNT_ID_TOOLS = frozenset({"company_news", "get_churn_likelihood"})


def is_fixture_account_key(account_id: str) -> bool:
    return account_id.startswith("acc-")


def fixture_account_key_to_uuid(account_key: str) -> str:
    """Return a deterministic UUID that satisfies the Syncly AccountId v4 contract."""
    digest = bytearray(uuid.uuid5(FIXTURE_ACCOUNT_NAMESPACE, account_key).bytes)
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def resolve_fixture_record_key(record_id: str, *, records: dict[str, Any]) -> str | None:
    """Map a fixture record key or canonical eval UUID back to the fixture key."""
    if record_id in records:
        return record_id
    for record_key in records:
        if not isinstance(record_key, str):
            continue
        if fixture_account_key_to_uuid(record_key) == record_id:
            return record_key
    return None


def _named_account_query_matches(query: Any, needle: str) -> bool:
    """Return True when a search alias is a whole token in the lookup string."""
    if not isinstance(query, str):
        return False
    normalized = query.strip().lower()
    if len(normalized) < _NAMED_ACCOUNT_QUERY_MIN_LENGTH:
        return False
    if normalized == needle:
        return True
    return re.search(rf"(?<!\w){re.escape(normalized)}(?!\w)", needle) is not None


def resolve_named_account_key(account_id: str, *, accounts: dict[str, Any]) -> str | None:
    """Map a fixture key, UUID, account name, or unique search alias to the account key."""
    resolved = resolve_fixture_record_key(account_id, records=accounts)
    if resolved is not None:
        return resolved
    needle = account_id.strip().lower()
    if not needle:
        return None
    name_matches: list[str] = []
    query_matches: list[str] = []
    for key, account in accounts.items():
        if not isinstance(key, str) or not isinstance(account, dict):
            continue
        name = account.get("name")
        if isinstance(name, str) and name.lower() == needle:
            name_matches.append(key)
        queries = account.get("search_queries")
        if not isinstance(queries, list):
            continue
        if any(_named_account_query_matches(query, needle) for query in queries):
            query_matches.append(key)
    if len(name_matches) == 1:
        return name_matches[0]
    unique_queries = list(dict.fromkeys(query_matches))
    if len(unique_queries) == 1:
        return unique_queries[0]
    return None


def resolve_fixture_account_key(account_id: str, *, accounts: dict[str, Any]) -> str | None:
    """Map a fixture account key or canonical eval UUID back to the fixture key."""
    return resolve_fixture_record_key(account_id, records=accounts)


def normalize_eval_tool_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Normalize fixture-specific tool arguments before schema validation."""
    if tool_name not in FIXTURE_UUID_ACCOUNT_ID_TOOLS:
        return args
    account_id = args.get("account_id")
    if not isinstance(account_id, str) or not is_fixture_account_key(account_id):
        return args
    return {**args, "account_id": fixture_account_key_to_uuid(account_id)}


__all__ = [
    "FIXTURE_ACCOUNT_NAMESPACE",
    "FIXTURE_UUID_ACCOUNT_ID_TOOLS",
    "fixture_account_key_to_uuid",
    "is_fixture_account_key",
    "normalize_eval_tool_args",
    "resolve_fixture_account_key",
    "resolve_fixture_record_key",
    "resolve_named_account_key",
]
