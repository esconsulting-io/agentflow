"""Unit tests for PostgreSQL conversation grant persistence."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import cast

import pytest

from agentflow_core.database.base import ConversationContextRefData, ConversationGrantData
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.migration_models import ConversationContextRef
from tests.utils.postgresql_helpers import make_postgresql_db


class _ExecuteResult:
    def __init__(self, grant: object | None) -> None:
        self._grant = grant

    def scalar_one_or_none(self):
        return self._grant


class _Transaction:
    """``session.begin()``: commits on a clean exit, as the real transaction does."""

    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            await self._session.commit()
        return False


class _GrantSession:
    def __init__(self, grant: object | None, captured: dict[str, object]) -> None:
        self._grant = grant
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt):
        self._captured["stmt"] = stmt
        return _ExecuteResult(self._grant)

    async def commit(self):
        self._captured["committed"] = True

    def begin(self):
        return _Transaction(self)


class _GrantSessionFactory:
    def __init__(self, grant: object | None, captured: dict[str, object]) -> None:
        self._grant = grant
        self._captured = captured

    def __call__(self):
        return _GrantSession(self._grant, self._captured)


class _ContextRefScalarResult:
    def __init__(self, refs: list[ConversationContextRef]) -> None:
        self._refs = refs

    def all(self) -> list[ConversationContextRef]:
        return self._refs


class _ContextRefExecuteResult:
    def __init__(self, refs: list[ConversationContextRef]) -> None:
        self._refs = refs

    def scalars(self) -> _ContextRefScalarResult:
        return _ContextRefScalarResult(self._refs)


class _ContextRefSession:
    def __init__(self, refs: list[ConversationContextRef], captured: dict[str, object]) -> None:
        self._refs = refs
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt):
        self._captured["stmt"] = stmt
        return _ContextRefExecuteResult(self._refs)

    def add(self, ref: ConversationContextRef) -> None:
        self._captured.setdefault("added", []).append(ref)

    async def delete(self, ref: ConversationContextRef) -> None:
        self._captured.setdefault("deleted", []).append(ref)

    async def commit(self) -> None:
        self._captured["committed"] = True

    async def flush(self) -> None:
        return None

    def begin(self):
        return _Transaction(self)


class _ContextRefSessionFactory:
    def __init__(self, refs: list[ConversationContextRef], captured: dict[str, object]) -> None:
        self._refs = refs
        self._captured = captured

    def __call__(self):
        return _ContextRefSession(self._refs, self._captured)


async def test_upsert_conversation_grant_does_not_mutate_owner_grant() -> None:
    existing_owner_grant = SimpleNamespace(
        grant_source="owner",
        access_level="owner",
    )
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _GrantSessionFactory(existing_owner_grant, captured)

    with pytest.raises(ValueError, match="Owner grants cannot be changed"):
        await ConversationGrantStore(db).upsert_conversation_grant(
            ConversationGrantData(
                conversation_id="conv_1",
                grantee_type="user",
                grantee_id="auth0|owner",
                access_level="viewer",
                grant_source="direct_share",
            )
        )

    assert "committed" not in captured
    assert existing_owner_grant.grant_source == "owner"
    assert existing_owner_grant.access_level == "owner"


async def test_replace_conversation_context_refs_exactly_replaces_existing_set() -> None:
    now = datetime(2026, 5, 23)
    kept_ref = ConversationContextRef(
        id="ccr_keep",
        conversation_id="conv_1",
        ref_system="contoso",
        ref_type="account",
        ref_id="acc_1",
        relationship="primary",
        label="Old",
        extra_metadata={"stale": True},
        created_at=now,
        updated_at=now,
    )
    dropped_ref = ConversationContextRef(
        id="ccr_drop",
        conversation_id="conv_1",
        ref_system="contoso",
        ref_type="opportunity",
        ref_id="opp_1",
        relationship="related",
        label="Drop",
        created_at=now,
        updated_at=now,
    )
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _ContextRefSessionFactory([kept_ref, dropped_ref], captured)

    refs = await ConversationStore(db).replace_conversation_context_refs(
        "conv_1",
        [
            ConversationContextRefData(
                conversation_id="conv_1",
                ref_system="contoso",
                ref_type="account",
                ref_id="acc_1",
                relationship="primary",
                label=None,
                metadata={},
            ),
            ConversationContextRefData(
                conversation_id="conv_1",
                ref_system="contoso",
                ref_type="contact",
                ref_id="contact_1",
                label="Ada",
                metadata={"role": "buyer"},
            ),
        ],
    )

    assert captured["committed"] is True
    assert captured["deleted"] == [dropped_ref]
    assert len(captured["added"]) == 1
    assert kept_ref.label is None
    assert kept_ref.extra_metadata == {}
    assert {ref.ref_id for ref in refs} == {"acc_1", "contact_1"}


async def test_replace_conversation_context_refs_normalizes_legacy_none_metadata() -> None:
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _ContextRefSessionFactory([], captured)
    legacy_ref = ConversationContextRefData.model_construct(
        conversation_id="conv_1",
        ref_system="contoso",
        ref_type="schedule",
        ref_id="schedule-run-4b1f44a1-9b29-42c6-8e16-01c0fa2593ab",
        relationship="primary",
        label=None,
        metadata=None,
    )

    refs = await ConversationStore(db).replace_conversation_context_refs("conv_1", [legacy_ref])

    assert captured["committed"] is True
    added_refs = cast(list[ConversationContextRef], captured["added"])
    assert len(added_refs) == 1
    assert added_refs[0].extra_metadata == {}
    assert refs[0].metadata == {}
