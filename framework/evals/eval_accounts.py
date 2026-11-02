"""Deterministic eval account identifiers for live eval tools."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
import uuid

_NAMED_ACCOUNT_QUERY_MIN_LENGTH = 3

EVAL_ACCOUNT_NAMESPACE = uuid.UUID("a3f2c1d0-4e5b-6789-abcd-ef0123456789")
# Initial-state collections whose records the environment identifies by key or by the key's canonical UUID.
EVAL_RECORD_COLLECTIONS = ("accounts", "contacts", "opportunities")


def eval_account_key_to_uuid(account_key: str) -> str:
    """Return a deterministic UUID that satisfies the Syncly AccountId v4 contract."""
    digest = bytearray(uuid.uuid5(EVAL_ACCOUNT_NAMESPACE, account_key).bytes)
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def eval_record_uuids(initial_state: Mapping[str, object]) -> dict[str, str]:
    """Map each seeded account, contact, and opportunity key to the canonical UUID the environment hands out for it."""
    return {
        key: eval_account_key_to_uuid(key)
        for collection in EVAL_RECORD_COLLECTIONS
        if isinstance(records := initial_state.get(collection), dict)
        for key in records
    }


def resolve_eval_record_key(record_id: str, *, records: dict[str, Any]) -> str | None:
    """Map an environment record key or canonical eval UUID back to the environment key."""
    if record_id in records:
        return record_id
    for record_key in records:
        if not isinstance(record_key, str):
            continue
        if eval_account_key_to_uuid(record_key) == record_id:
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
    """Map an environment key, UUID, account name, or unique search alias to the account key."""
    resolved = resolve_eval_record_key(account_id, records=accounts)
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


def resolve_eval_record_uuid(record_key: str, *, argument_schema: Mapping[str, object]) -> str:
    """Return the canonical eval UUID when the argument's declared ``pattern`` rejects the key but accepts the UUID.

    A tool that declares no pattern, or one the key already satisfies, receives the key unchanged.
    """
    pattern = argument_schema.get("pattern")
    if not isinstance(pattern, str) or re.fullmatch(pattern, record_key) is not None:
        return record_key
    record_uuid = eval_account_key_to_uuid(record_key)
    return record_uuid if re.fullmatch(pattern, record_uuid) is not None else record_key


__all__ = [
    "EVAL_ACCOUNT_NAMESPACE",
    "EVAL_RECORD_COLLECTIONS",
    "eval_account_key_to_uuid",
    "eval_record_uuids",
    "resolve_eval_record_key",
    "resolve_eval_record_uuid",
    "resolve_named_account_key",
]
