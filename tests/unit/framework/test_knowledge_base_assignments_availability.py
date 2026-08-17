from typing import Any
import uuid

import pytest
from sqlalchemy.dialects import postgresql

from framework.services.knowledge_base_assignments import validate_knowledge_base_ids

pytestmark = pytest.mark.unit


class _Rows:
    def __init__(self, ids: list[uuid.UUID]) -> None:
        self.ids = ids

    def scalars(self) -> "_Rows":
        return self

    def all(self) -> list[uuid.UUID]:
        return self.ids


class _Session:
    def __init__(self, ids: list[uuid.UUID]) -> None:
        self.ids = ids
        self.statement: Any = None

    async def execute(self, statement: Any) -> _Rows:
        self.statement = statement
        return _Rows(self.ids)


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


class _Database:
    def __init__(self, session: _Session) -> None:
        self.async_session_factory = lambda: _SessionContext(session)


@pytest.mark.asyncio
async def test_new_registration_requires_an_available_knowledge_base() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _Session([knowledge_base_id])

    result = await validate_knowledge_base_ids(
        _Database(session),
        [str(knowledge_base_id)],
    )

    assert result == [str(knowledge_base_id)]
    query = str(session.statement)
    assert "knowledge_bases.available IS true" in query
    assert "agent_knowledge_bases" not in query


@pytest.mark.asyncio
async def test_existing_registration_can_retain_an_unavailable_knowledge_base() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _Session([knowledge_base_id])

    result = await validate_knowledge_base_ids(
        _Database(session),
        [str(knowledge_base_id)],
        agent_id="agent-1",
    )

    assert result == [str(knowledge_base_id)]
    query = str(session.statement)
    assert "knowledge_bases.available IS true" in query
    assert "agent_knowledge_bases" in query
    assert "agent_knowledge_bases.is_active IS true" in query


@pytest.mark.asyncio
async def test_assignment_transaction_holds_a_shared_availability_lock() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _Session([knowledge_base_id])

    result = await validate_knowledge_base_ids(
        _Database(session),
        [str(knowledge_base_id)],
        agent_id="agent-1",
        session=session,
        lock_for_assignment=True,
    )

    assert result == [str(knowledge_base_id)]
    query = str(session.statement.compile(dialect=postgresql.dialect()))
    assert "FOR SHARE" in query


@pytest.mark.asyncio
async def test_unavailable_new_registration_is_rejected() -> None:
    knowledge_base_id = uuid.uuid4()

    with pytest.raises(
        ValueError,
        match="not found, inactive, or unavailable",
    ):
        await validate_knowledge_base_ids(
            _Database(_Session([])),
            [str(knowledge_base_id)],
        )
