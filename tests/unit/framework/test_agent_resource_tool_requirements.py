from types import SimpleNamespace
from typing import Any

import pytest

import framework.services.agent_resource_tool_requirements as requirements
from framework.services.agent_resource_tool_requirements import (
    attach_agent_resource_with_required_tools,
    expand_required_tool_ids,
)

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def fetchall(self) -> list[SimpleNamespace]:
        return self._rows

    def one(self) -> SimpleNamespace:
        assert len(self._rows) == 1
        return self._rows[0]


class _Session:
    def __init__(
        self,
        *,
        tools: dict[str, str],
        skills: dict[str, SimpleNamespace] | None = None,
        related_sub_agent_names: set[str] | None = None,
        resource_snapshot: SimpleNamespace | None = None,
        related_agents: list[str] | None = None,
    ) -> None:
        self.tools = tools
        self.skills = skills or {}
        self.related_sub_agent_names = related_sub_agent_names or set()
        self.resource_snapshot = resource_snapshot
        self.related_agents = related_agents or []

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, statement, params=None) -> _Result:
        sql = str(statement)
        params = params or {}
        if "FROM skills" in sql:
            return _Result([self.skills[skill_id] for skill_id in params["skill_ids"] if skill_id in self.skills])
        if "FROM agent_subagents" in sql:
            names = self.related_sub_agent_names or set(self.related_agents)
            return _Result([SimpleNamespace(name=name) for name in names])
        if "ARRAY(" in sql:
            assert self.resource_snapshot is not None
            return _Result([self.resource_snapshot])
        if "id::text = ANY" in sql:
            selected_ids = set(params["tool_ids"])
            return _Result(
                [
                    SimpleNamespace(id=tool_id, name=name)
                    for name, tool_id in self.tools.items()
                    if tool_id in selected_ids
                ]
            )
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
        related_sub_agent_names: set[str] | None = None,
        resource_snapshot: SimpleNamespace | None = None,
        related_agents: list[str] | None = None,
    ) -> None:
        self.session = _Session(
            tools=tools,
            skills=skills,
            related_sub_agent_names=related_sub_agent_names,
            resource_snapshot=resource_snapshot,
            related_agents=related_agents,
        )
        self.assignments: list[tuple[str, str]] = []

    def async_session_factory(self) -> _Session:
        return self.session

    async def assign_tool_to_agent(self, agent_id: str, tool_id: str) -> None:
        self.assignments.append((agent_id, tool_id))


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
            "list_knowledge_bases": "tool-list-kbs",
            "read_kb_document": "tool-read-kb-document",
            "retrieval": "tool-retrieval",
            "search_web": "tool-search-web",
        },
        skills={
            "skill-research": SimpleNamespace(
                name="Research",
                required_tools=[],
                required_any_tools=["retrieval", "search_web"],
            )
        },
    )

    result = await expand_required_tool_ids(
        db,
        tool_ids=["tool-calculator"],
        kb_ids=["kb-product-docs"],
        skill_ids=["skill-research"],
        artifact_ids=[],
    )

    assert result == ["tool-calculator", "tool-load-skill"]

    explicit = await expand_required_tool_ids(
        db,
        tool_ids=["tool-calculator", "tool-retrieval"],
        kb_ids=["kb-product-docs"],
        skill_ids=["skill-research"],
        artifact_ids=[],
    )

    assert explicit == ["tool-calculator", "tool-retrieval", "tool-load-skill"]

    skill_only = await expand_required_tool_ids(
        db,
        tool_ids=["tool-calculator"],
        kb_ids=[],
        skill_ids=["skill-research"],
        artifact_ids=[],
    )

    assert skill_only == ["tool-calculator", "tool-load-skill", "tool-retrieval"]


@pytest.mark.asyncio
async def test_skill_requirements_add_loader_exact_tools_and_first_missing_alternative() -> None:
    db = _DB(
        tools={
            "load_skill": "tool-load-skill",
            "search_web": "tool-search-web",
            "url_context": "tool-url-context",
            "news_search": "tool-news-search",
        },
        skills={
            "skill-research": SimpleNamespace(
                name="Research",
                required_tools=["search_web"],
                required_any_tools=["url_context", "news_search"],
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
async def test_skill_requirements_choose_first_active_alternative() -> None:
    db = _DB(
        tools={
            "load_skill": "tool-load-skill",
            "news_search": "tool-news-search",
        },
        skills={
            "skill-research": SimpleNamespace(
                name="Research",
                required_tools=[],
                required_any_tools=["url_context", "news_search"],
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

    assert result == ["tool-load-skill", "tool-news-search"]


@pytest.mark.asyncio
async def test_related_subagent_satisfies_required_any_callable() -> None:
    db = _DB(
        tools={"load_skill": "tool-load-skill"},
        skills={
            "skill-communications": SimpleNamespace(
                name="Customer communications",
                required_tools=[],
                required_any_tools=["RecordsAgent", "MeetingsAgent", "EmailsAgent"],
            )
        },
        related_agents=["RecordsAgent"],
    )

    result = await expand_required_tool_ids(
        db,
        agent_id="agent-main",
        tool_ids=[],
        kb_ids=[],
        skill_ids=["skill-communications"],
        artifact_ids=[],
    )

    assert result == ["tool-load-skill"]


@pytest.mark.asyncio
async def test_related_sub_agent_satisfies_skill_alternative_without_a_tool_assignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _acquire_locks(_session, _keys) -> None:
        return None

    monkeypatch.setattr(requirements, "acquire_locks", _acquire_locks)
    db = _DB(
        tools={"load_skill": "tool-load-skill"},
        skills={
            "skill-communications": SimpleNamespace(
                name="Customer communications",
                required_tools=[],
                required_any_tools=["RecordsAgent", "MeetingsAgent", "EmailsAgent"],
            )
        },
        related_sub_agent_names={"EmailsAgent"},
        resource_snapshot=SimpleNamespace(
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
        ),
    )

    result, preserve_sources = await requirements.resolve_agent_tool_snapshot(
        db.session,
        "agent-main",
        requested_tool_ids=[],
        requested_kb_ids=[],
        requested_skill_ids=["skill-communications"],
        requested_artifact_ids=[],
    )

    assert result == ["tool-load-skill"]
    assert preserve_sources is False


@pytest.mark.asyncio
async def test_resource_only_update_treats_marker_owned_kb_tool_as_a_satisfied_skill_alternative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _acquire_locks(_session, _keys) -> None:
        return None

    monkeypatch.setattr(requirements, "acquire_locks", _acquire_locks)
    db = _DB(
        tools={
            "retrieval": "tool-retrieval",
            "load_skill": "tool-load-skill",
            "search_web": "tool-search-web",
        },
        skills={
            "skill-research": SimpleNamespace(
                name="Research",
                required_tools=[],
                required_any_tools=["retrieval", "search_web"],
            )
        },
        resource_snapshot=SimpleNamespace(
            tool_ids=["tool-retrieval"],
            kb_ids=["kb-current"],
            skill_ids=[],
            artifact_ids=[],
        ),
    )

    result, preserve_sources = await requirements.resolve_agent_tool_snapshot(
        db.session,
        "agent-main",
        requested_tool_ids=None,
        requested_kb_ids=None,
        requested_skill_ids=["skill-research"],
        requested_artifact_ids=None,
    )

    assert result == ["tool-retrieval", "tool-load-skill"]
    assert preserve_sources is True


@pytest.mark.asyncio
async def test_missing_required_tool_fails_with_exact_names() -> None:
    db = _DB(tools={"list_knowledge_bases": "tool-list-kbs"})

    with pytest.raises(ValueError, match="Required tools are missing or inactive: retrieval, read_kb_document"):
        await expand_required_tool_ids(
            db,
            tool_ids=[],
            kb_ids=["kb-product-docs"],
            skill_ids=[],
            artifact_ids=[],
        )


async def _stub_transaction_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _acquire_locks(_session, _keys) -> None:
        return None

    async def _current(_session, _agent_id: str):
        return ["tool-current"], ["kb-current"], ["skill-current"], ["artifact-current"]

    async def _expand(_session, **_kwargs):
        return ["tool-current", "tool-required"]

    monkeypatch.setattr(requirements, "acquire_locks", _acquire_locks)
    monkeypatch.setattr(requirements, "_current_resource_ids_in_session", _current)
    monkeypatch.setattr(requirements, "_expand_required_tool_ids_in_session", _expand)


@pytest.mark.asyncio
async def test_kb_attachment_is_atomic_and_leaves_capability_rows_to_the_marker_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stub_transaction_reads(monkeypatch)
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
