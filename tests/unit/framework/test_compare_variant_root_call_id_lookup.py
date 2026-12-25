"""Compare-variant group lookup must match handles literally.

``list_conversation_root_call_ids_with_prefix`` resolves the members of a
compare group, and the caller drives those ids straight into a soft delete
(``mark_conversation_parts_replaced_by_root_call_ids``). Handles are
``agent_<8hex>`` and the variant separator is ``__v``, so an unescaped LIKE
pattern turns three of the literal characters into single-character wildcards
and can reach rows outside the group.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR
from tests.utils.postgresql_helpers import make_postgresql_db

_BASE_HANDLE = "agent_397500f5"
# A root execution from an unrelated turn. It is not in the group, but it does
# carry a character at every position where the unescaped pattern would have
# placed a wildcard: ``agent`` + any + ``397500f5`` + any + any + ``v``.
_UNRELATED_HANDLE = "agent-397500f5-0v1"


class _Row:
    def __init__(self, root_call_id: str) -> None:
        self.root_call_id = root_call_id


class _CapturingSession:
    def __init__(self) -> None:
        self.statement: Any = None
        self.params: dict[str, Any] = {}

    async def execute(self, statement: Any, params: dict[str, Any]) -> list[_Row]:
        self.statement = statement
        self.params = params
        return [_Row(_BASE_HANDLE)]


class _SessionContext:
    def __init__(self, session: _CapturingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _CapturingSession:
        return self.session

    async def __aexit__(self, *_args: object) -> None:
        return None


def _like_matches(candidate: str, pattern: str, escape: str) -> bool:
    """Evaluate the pattern with a real SQL engine, not a hand-rolled regex."""
    with sqlite3.connect(":memory:") as connection:
        matched = connection.execute("SELECT ? LIKE ? ESCAPE ?", (candidate, pattern, escape)).fetchone()[0]
    return bool(matched)


async def test_variant_lookup_pattern_matches_only_real_group_members() -> None:
    database = make_postgresql_db()
    session = _CapturingSession()
    database._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await ConversationPartStore(database).list_conversation_root_call_ids_with_prefix(
        conversation_id="conv_compare",
        base_root_call_id=_BASE_HANDLE,
        variant_separator=COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
    )

    sql = str(session.statement)
    assert "LIKE :variant_pattern ESCAPE '\\'" in sql
    # The base handle is matched by equality, never by the pattern.
    assert session.params["base"] == _BASE_HANDLE

    pattern = session.params["variant_pattern"]
    assert _like_matches(f"{_BASE_HANDLE}__v1", pattern, "\\")
    assert _like_matches(f"{_BASE_HANDLE}__v2", pattern, "\\")
    assert not _like_matches(_UNRELATED_HANDLE, pattern, "\\")
    # A handle that merely starts with this one's text stays out of the group.
    assert not _like_matches(f"{_BASE_HANDLE}00__v1", pattern, "\\")
    # Without escaping the literal underscores, the unrelated handle is swept in
    # — and every row under it would be soft-deleted with the losing variants.
    assert _like_matches(_UNRELATED_HANDLE, f"{_BASE_HANDLE}{COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR}%", "\\")
