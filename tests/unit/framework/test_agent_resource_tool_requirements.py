from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import framework.services.agent_resource_tool_requirements as requirements
from framework.services.agent_resource_tool_requirements import (
    attach_agent_resource_with_required_tools,
    expand_required_tool_ids,
)
from framework.services.knowledge_base_assignments import KnowledgeBaseAssignmentAuthorization

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def fetchall(self) -> list[SimpleNamespace]:
        return self._rows


class _Session:
    def __init__(
        self,
        *,
        tools: dict[str, str],
        skills: dict[str, SimpleNamespace] | None = None,
    ) -> None:
        self.tools = tools
        self.skills = skills or {}

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def scalar(self, statement, params=None) -> bool:
        assert "source = :source" in str(statement)
        return False

    async def execute(self, statement, params=None) -> _Result:
        sql = str(statement)
        params = params or {}
        if "FROM skills" in sql:
            return _Result([self.skills[skill_id] for skill_id in params["skill_ids"] if skill_id in self.skills])
        if "name = ANY" in sql:
            requested_names = set(params["tool_names"])
            return _Result(
                [
                    SimpleNamespace(id=tool_id, name=name)
                    for name, tool_id in self.tools.items()
                    if name in requested_names
                ]
            )
        raise AssertionError(f"Unexpected SQL: {sql}")


class _DB:
    def __init__(
        self,
        *,
        tools: dict[str, str],
        skills: dict[str, SimpleNamespace] | None = None,
    ) -> None:
        self.session = _Session(tools=tools, skills=skills)

    def async_session_factory(self) -> _Session:
        return self.session


class _TransactionalSession:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.exit_exception: type[BaseException] | None = None

    async def __aenter__(self) -> "_TransactionalSession":
        self.events.append("enter")
        return self

    async def __aexit__(self, exc_type, _exc, _traceback) -> bool:
        self.exit_exception = exc_type
        self.events.append("exit")
        return False

    async def commit(self) -> None:
        self.events.append("commit")


class _TransactionalDB:
    def __init__(self, *, fail_replace: bool = False) -> None:
        self.events: list[str] = []
        self.session = _TransactionalSession(self.events)
        self.fail_replace = fail_replace
        self.replace_kwargs: dict[str, Any] | None = None

    def async_session_factory(self) -> _TransactionalSession:
        return self.session

    async def replace_agent_assignments_in_session(self, _session, agent_id: str, **kwargs: Any) -> None:
        self.events.append("replace")
        self.replace_kwargs = {"agent_id": agent_id, **kwargs}
        if self.fail_replace:
            raise ValueError("replacement failed")


@pytest.mark.asyncio
async def test_knowledge_base_capability_tools_are_left_to_marker_convergence() -> None:
    db = _DB(
        tools={
            "calculator": "tool-calculator",
            "load_skill": "tool-load-skill",
            "read_kb_document": "tool-read-kb-document",
            "view_slides": "tool-view-slides",
            "retrieval": "tool-retrieval",
        },
        skills={
            "skill-research": SimpleNamespace(
                name="Research",
                required_tools=["retrieval"],
            )
        },
    )

    # The skill hard-requires ``retrieval``, but an attached KB also converges
    # ``retrieval`` through its capability marker. Marker convergence owns that
    # row, so it must not be assigned again here.
    result = await expand_required_tool_ids(
        db,
        tool_ids=["tool-calculator"],
        kb_ids=["kb-product-docs"],
        skill_ids=["skill-research"],
        artifact_ids=[],
    )

    assert result == ["tool-calculator", "tool-load-skill"]

    # Without a KB, the skill's ``retrieval`` requirement is assigned normally.
    skill_only = await expand_required_tool_ids(
        db,
        tool_ids=["tool-calculator"],
        kb_ids=[],
        skill_ids=["skill-research"],
        artifact_ids=[],
    )

    assert skill_only == ["tool-calculator", "tool-load-skill", "tool-retrieval"]


@pytest.mark.asyncio
async def test_skill_requirements_add_loader_and_all_required_tools() -> None:
    db = _DB(
        tools={
            "load_skill": "tool-load-skill",
            "search_web": "tool-search-web",
            "url_context": "tool-url-context",
        },
        skills={
            "skill-research": SimpleNamespace(
                name="Research",
                required_tools=["search_web", "url_context"],
            )
        },
    )

    result = await expand_required_tool_ids(
        db,
        tool_ids=[],
        kb_ids=[],
        skill_ids=["skill-research"],
        artifact_ids=[],
    )

    assert result == ["tool-load-skill", "tool-search-web", "tool-url-context"]


@pytest.mark.asyncio
async def test_missing_required_tool_fails_with_exact_names() -> None:
    db = _DB(tools={})

    with pytest.raises(ValueError, match="Required tools are missing or inactive: retrieval, read_kb_document"):
        await expand_required_tool_ids(
            db,
            tool_ids=[],
            kb_ids=["kb-product-docs"],
            skill_ids=[],
            artifact_ids=[],
        )


async def _stub_transaction_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    async def _acquire_locks(_session, _keys) -> None:
        return None

    async def _current(_session, _agent_id: str):
        return ["tool-current"], ["kb-current"], ["skill-current"], ["artifact-current"]

    async def _expand(_session, **_kwargs):
        return ["tool-current", "tool-required"]

    async def _required_artifacts(_session, _skill_id: str) -> list[str]:
        return []

    validate_kbs = AsyncMock(side_effect=lambda _db, kb_ids, **_kwargs: kb_ids)

    monkeypatch.setattr(requirements, "acquire_locks", _acquire_locks)
    monkeypatch.setattr(requirements, "_current_resource_ids_in_session", _current)
    monkeypatch.setattr(requirements, "_expand_required_tool_ids_in_session", _expand)
    monkeypatch.setattr(requirements, "_required_artifact_ids_in_session", _required_artifacts)
    monkeypatch.setattr(requirements, "validate_knowledge_base_ids", validate_kbs)
    return validate_kbs


@pytest.mark.asyncio
async def test_kb_attachment_is_atomic_and_leaves_capability_rows_to_the_marker_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validate_kbs = await _stub_transaction_reads(monkeypatch)
    db = _TransactionalDB()

    await attach_agent_resource_with_required_tools(
        db,
        "agent-research",
        resource_type="knowledge_base",
        resource_id="kb-new",
    )

    assert db.replace_kwargs == {
        "agent_id": "agent-research",
        "tool_ids": None,
        "kb_ids": ["kb-current", "kb-new"],
        "skill_ids": None,
        "artifact_ids": None,
        "preserve_existing_tool_sources": True,
        "add_artifact_ids": False,
    }
    assert db.events == ["enter", "replace", "commit", "exit"]
    assert db.session.exit_exception is None
    validate_kbs.assert_awaited_once_with(
        db,
        ["kb-current", "kb-new"],
        agent_id="agent-research",
        session=db.session,
        lock_for_assignment=True,
        authorize_assignment=None,
    )


@pytest.mark.asyncio
async def test_kb_attachment_hides_retained_assignment_from_the_validation_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stub_transaction_reads(monkeypatch)
    runtime_hidden_kb_id = "11111111-1111-4111-8111-111111111111"
    owner_hidden_kb_id = "22222222-2222-4222-8222-222222222222"
    visible_kb_id = "33333333-3333-4333-8333-333333333333"
    new_kb_id = "44444444-4444-4444-8444-444444444444"

    async def _current(_session, _agent_id: str):
        return (
            ["tool-current"],
            [runtime_hidden_kb_id, owner_hidden_kb_id, visible_kb_id],
            ["skill-current"],
            ["artifact-current"],
        )

    authorizer = AsyncMock(
        return_value=KnowledgeBaseAssignmentAuthorization(
            readable_ids=frozenset({visible_kb_id, new_kb_id}),
            manageable_ids=frozenset({visible_kb_id, new_kb_id}),
        )
    )
    validate_kbs = AsyncMock(return_value=[visible_kb_id, new_kb_id, runtime_hidden_kb_id, owner_hidden_kb_id])
    monkeypatch.setattr(requirements, "_current_resource_ids_in_session", _current)
    monkeypatch.setattr(
        requirements,
        "runtime_visible_knowledge_base_ids",
        lambda kb_ids: [kb_id for kb_id in kb_ids if kb_id != runtime_hidden_kb_id],
    )
    monkeypatch.setattr(requirements, "validate_knowledge_base_ids", validate_kbs)
    db = _TransactionalDB()

    await attach_agent_resource_with_required_tools(
        db,
        "agent-research",
        resource_type="knowledge_base",
        resource_id=new_kb_id,
        authorize_kb_assignment=authorizer,
    )

    authorizer.assert_awaited_once_with([owner_hidden_kb_id, visible_kb_id], db.session)
    validate_kbs.assert_awaited_once_with(
        db,
        [visible_kb_id, new_kb_id],
        agent_id="agent-research",
        session=db.session,
        lock_for_assignment=True,
        authorize_assignment=authorizer,
    )
    assert db.replace_kwargs is not None
    assert db.replace_kwargs["kb_ids"] == [
        visible_kb_id,
        new_kb_id,
        runtime_hidden_kb_id,
        owner_hidden_kb_id,
    ]


@pytest.mark.asyncio
async def test_kb_attachment_redacts_validator_details_about_retained_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stub_transaction_reads(monkeypatch)
    hidden_kb_id = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(
        requirements,
        "validate_knowledge_base_ids",
        AsyncMock(side_effect=ValueError(f"unavailable: {hidden_kb_id}")),
    )
    db = _TransactionalDB()

    with pytest.raises(ValueError) as exc_info:
        await attach_agent_resource_with_required_tools(
            db,
            "agent-research",
            resource_type="knowledge_base",
            resource_id="22222222-2222-4222-8222-222222222222",
        )

    assert str(exc_info.value) == "Knowledge base assignment could not be updated."
    assert hidden_kb_id not in str(exc_info.value)
    assert db.replace_kwargs is None


@pytest.mark.asyncio
async def test_resource_and_required_tools_do_not_commit_when_snapshot_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stub_transaction_reads(monkeypatch)
    db = _TransactionalDB(fail_replace=True)

    with pytest.raises(ValueError, match="replacement failed"):
        await attach_agent_resource_with_required_tools(
            db,
            "agent-research",
            resource_type="skill",
            resource_id="skill-new",
        )

    assert db.replace_kwargs == {
        "agent_id": "agent-research",
        "tool_ids": ["tool-current", "tool-required"],
        "kb_ids": None,
        "skill_ids": ["skill-current", "skill-new"],
        "artifact_ids": None,
        "preserve_existing_tool_sources": True,
        "add_artifact_ids": False,
    }
    assert db.events == ["enter", "replace", "exit"]
    assert db.session.exit_exception is ValueError


@pytest.mark.asyncio
async def test_artifact_attachment_preserves_existing_assignment_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stub_transaction_reads(monkeypatch)
    db = _TransactionalDB()

    await attach_agent_resource_with_required_tools(
        db,
        "agent-research",
        resource_type="artifact",
        resource_id="artifact-new",
    )

    assert db.replace_kwargs == {
        "agent_id": "agent-research",
        "tool_ids": ["tool-current", "tool-required"],
        "kb_ids": None,
        "skill_ids": None,
        "artifact_ids": ["artifact-new"],
        "preserve_existing_tool_sources": True,
        "add_artifact_ids": True,
    }
