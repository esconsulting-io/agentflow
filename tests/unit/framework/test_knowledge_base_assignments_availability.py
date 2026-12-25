from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest
from sqlalchemy.dialects import postgresql

from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.knowledge.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorization,
    runtime_visible_knowledge_base_ids,
    validate_knowledge_base_ids,
)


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
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Rows:
        self.statement = statement
        self.statements.append(statement)
        return _Rows(self.ids)


class _SequencedSession(_Session):
    def __init__(self, results: list[list[uuid.UUID]]) -> None:
        super().__init__([])
        self.results = iter(results)

    async def execute(self, statement: Any) -> _Rows:
        self.statement = statement
        self.statements.append(statement)
        return _Rows(next(self.results))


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


def test_runtime_visible_kb_ids_hide_durable_assignments_outside_signed_projection() -> None:
    principal = SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        runtime_effective_config={},
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [
                    {"resource_type": "knowledge_base", "resource_id": "kb-allowed", "binding_action": "add"}
                ],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )

    assert runtime_visible_knowledge_base_ids(
        ["kb-allowed", "kb-hidden"],
        principal=principal,
    ) == ["kb-allowed"]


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


@pytest.mark.parametrize("token_use", ["user_exchange", "runtime_session"])
async def test_admin_configuration_is_not_limited_to_chat_retrieval_selection(token_use) -> None:
    from agentflow_core.context.tool_context import set_knowledge_bases
    from tests.fixtures.principals import authenticated_principal_fixture

    knowledge_base_id = str(uuid.uuid4())
    set_auth_principal(
        authenticated_principal_fixture(
            user_id="kb-author", tenant_name="tenant-a", token_use=token_use, token_scopes=("agentflow:admin",)
        )
    )
    set_knowledge_bases([])
    try:
        db = _Database(_Session([uuid.UUID(knowledge_base_id)]))
        if token_use == "user_exchange":
            assert await validate_knowledge_base_ids(db, [knowledge_base_id]) == [knowledge_base_id]
        else:
            with pytest.raises(ValueError, match="unavailable in this execution scope"):
                await validate_knowledge_base_ids(db, [knowledge_base_id])
    finally:
        clear_context()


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
    assert "agent_knowledge_bases.archived_at IS NULL" in query
    assert len(session.statements) == 2
    assert all("FOR UPDATE" not in str(statement) for statement in session.statements)


@pytest.mark.asyncio
async def test_selected_scope_authorizes_every_new_assignment() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _SequencedSession([[], [knowledge_base_id]])
    authorize = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({str(knowledge_base_id)}),
            manageable_ids=frozenset({str(knowledge_base_id)}),
        )
    )

    result = await validate_knowledge_base_ids(
        _Database(session),
        [str(knowledge_base_id)],
        agent_id="agent-1",
        authorize_assignment=authorize,
    )

    assert result == [str(knowledge_base_id)]
    authorize.assert_awaited_once_with([str(knowledge_base_id)], session)


@pytest.mark.asyncio
async def test_selected_scope_rejects_explicit_retained_assignment_that_is_no_longer_authorized() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _SequencedSession([[knowledge_base_id], [knowledge_base_id]])
    authorize = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset(),
            manageable_ids=frozenset(),
        )
    )

    with pytest.raises(ValueError, match="unavailable in this selected scope"):
        await validate_knowledge_base_ids(
            _Database(session),
            [str(knowledge_base_id)],
            agent_id="agent-1",
            authorize_assignment=authorize,
        )

    authorize.assert_awaited_once_with([str(knowledge_base_id)], session)


@pytest.mark.asyncio
async def test_locked_recheck_rederives_hidden_retention_from_original_request() -> None:
    requested_id = uuid.uuid4()
    foreign_retained_id = uuid.uuid4()
    authorize = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({str(requested_id)}),
            manageable_ids=frozenset({str(requested_id)}),
        )
    )
    first_session = _SequencedSession([[foreign_retained_id], [requested_id, foreign_retained_id]])
    first_pass = await validate_knowledge_base_ids(
        _Database(first_session),
        [str(requested_id)],
        agent_id="agent-1",
        authorize_assignment=authorize,
    )
    assert first_pass == [str(requested_id), str(foreign_retained_id)]

    locked_session = _SequencedSession([[], [requested_id]])
    locked_pass = await validate_knowledge_base_ids(
        _Database(locked_session),
        [str(requested_id)],
        agent_id="agent-1",
        session=locked_session,
        lock_for_assignment=True,
        authorize_assignment=authorize,
    )

    assert locked_pass == [str(requested_id)]
    assert authorize.await_args_list[-1].args[0] == [str(requested_id)]


@pytest.mark.asyncio
async def test_selected_scope_rejects_new_unauthorized_assignment() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _SequencedSession([[], [knowledge_base_id]])

    with pytest.raises(ValueError, match="unavailable in this selected scope"):
        await validate_knowledge_base_ids(
            _Database(session),
            [str(knowledge_base_id)],
            agent_id="agent-1",
            authorize_assignment=AsyncMock(
                return_value=KnowledgeBaseAssignmentAuthorization(
                    readable_ids=frozenset(),
                    manageable_ids=frozenset(),
                )
            ),
        )


@pytest.mark.asyncio
async def test_selected_scope_rejects_removal_of_visible_inherited_assignment() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _SequencedSession([[knowledge_base_id]])
    authorize = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({str(knowledge_base_id)}),
            manageable_ids=frozenset(),
        )
    )

    with pytest.raises(ValueError, match="cannot be removed from an inherited scope"):
        await validate_knowledge_base_ids(
            _Database(session),
            [],
            agent_id="agent-1",
            authorize_assignment=authorize,
        )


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
    assert len(session.statements) == 2
    assert all("FOR SHARE" in str(statement.compile(dialect=postgresql.dialect())) for statement in session.statements)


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


@pytest.mark.asyncio
async def test_runtime_assignment_rejects_kb_outside_signed_empty_projection() -> None:
    knowledge_base_id = uuid.uuid4()
    set_auth_principal(
        SimpleNamespace(
            runtime_provider="external",
            runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
            runtime_effective_config={},
            runtime_context={
                "effectiveConfigDetail": {
                    "effectiveResourceBindings": [],
                    "governedResourceTypes": ["knowledge_base"],
                    "resourceDecisions": [],
                }
            },
        )
    )
    try:
        with pytest.raises(ValueError, match="unavailable in this execution scope"):
            await validate_knowledge_base_ids(
                _Database(_Session([knowledge_base_id])),
                [str(knowledge_base_id)],
            )
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_runtime_scope_denial_rejects_an_explicit_existing_active_registration() -> None:
    knowledge_base_id = uuid.uuid4()
    set_auth_principal(
        SimpleNamespace(
            runtime_provider="external",
            runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
            runtime_effective_config={},
            runtime_context={
                "effectiveConfigDetail": {
                    "effectiveResourceBindings": [],
                    "governedResourceTypes": ["knowledge_base"],
                    "resourceDecisions": [],
                }
            },
        )
    )
    try:
        with pytest.raises(ValueError, match="unavailable in this execution scope"):
            await validate_knowledge_base_ids(
                _Database(_Session([knowledge_base_id])),
                [str(knowledge_base_id)],
                agent_id="agent-1",
            )
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_replacement_preserves_scoped_off_existing_registration_when_omitted() -> None:
    knowledge_base_id = uuid.uuid4()
    session = _Session([knowledge_base_id])
    set_auth_principal(
        SimpleNamespace(
            runtime_provider="external",
            runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
            runtime_effective_config={},
            runtime_context={
                "effectiveConfigDetail": {
                    "effectiveResourceBindings": [],
                    "governedResourceTypes": ["knowledge_base"],
                    "resourceDecisions": [],
                }
            },
        )
    )
    try:
        result = await validate_knowledge_base_ids(
            _Database(session),
            [],
            agent_id="agent-1",
        )
    finally:
        clear_context()

    assert result == [str(knowledge_base_id)]
    retained_query = str(session.statements[0])
    assert "agent_knowledge_bases.agent_id" in retained_query
    assert "agent_knowledge_bases.archived_at IS NULL" in retained_query
    assert "JOIN knowledge_bases" in retained_query
    assert "knowledge_bases.published_at IS NOT NULL AND knowledge_bases.archived_at IS NULL" in retained_query


@pytest.mark.asyncio
async def test_inactive_hidden_registration_is_dropped_without_disclosing_its_id() -> None:
    retired_id = uuid.uuid4()
    session = _SequencedSession([[retired_id], []])
    authorize = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset(),
            manageable_ids=frozenset(),
        )
    )

    result = await validate_knowledge_base_ids(
        _Database(session),
        [],
        agent_id="agent-1",
        authorize_assignment=authorize,
    )

    assert result == []
    authorize.assert_awaited_once_with([str(retired_id)], session)


@pytest.mark.asyncio
async def test_replacement_preserves_existing_registration_outside_request_selection() -> None:
    from agentflow_core.context.tool_context import clear_context, set_knowledge_bases

    selected_id = uuid.uuid4()
    omitted_id = uuid.uuid4()
    session = _SequencedSession([[selected_id, omitted_id], [selected_id, omitted_id]])
    set_knowledge_bases([str(selected_id)])
    try:
        result = await validate_knowledge_base_ids(
            _Database(session),
            [str(selected_id)],
            agent_id="agent-1",
        )
    finally:
        clear_context()

    assert result == [str(selected_id), str(omitted_id)]


@pytest.mark.asyncio
async def test_selection_hidden_inherited_registration_does_not_block_edit() -> None:
    from agentflow_core.context.tool_context import clear_context, set_knowledge_bases

    selected_id = uuid.uuid4()
    added_id = uuid.uuid4()
    inherited_id = uuid.uuid4()
    session = _SequencedSession(
        [[selected_id, inherited_id], [selected_id, added_id, inherited_id]],
    )
    authorize = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({str(selected_id), str(added_id), str(inherited_id)}),
            manageable_ids=frozenset({str(selected_id), str(added_id)}),
        )
    )
    set_knowledge_bases([str(selected_id), str(added_id)])
    try:
        result = await validate_knowledge_base_ids(
            _Database(session),
            [str(selected_id), str(added_id)],
            agent_id="agent-1",
            authorize_assignment=authorize,
        )
    finally:
        clear_context()

    assert result == [str(selected_id), str(added_id), str(inherited_id)]
