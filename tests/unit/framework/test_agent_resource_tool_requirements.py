from typing import Any
from unittest.mock import AsyncMock

import pytest

import framework.services.agent_resource_tool_requirements as requirements
from framework.services.agent_resource_tool_requirements import (
    attach_agent_resource_with_required_tools,
)

pytestmark = pytest.mark.unit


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


async def _stub_transaction_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    async def _acquire_locks(_session, _keys) -> None:
        return None

    async def _current(_session, _agent_id: str):
        return ["tool-current"], ["kb-current"], ["skill-current"], ["artifact-current"]

    validate_kbs = AsyncMock(side_effect=lambda _db, kb_ids, **_kwargs: kb_ids)

    monkeypatch.setattr(requirements, "acquire_locks", _acquire_locks)
    monkeypatch.setattr(requirements, "_current_resource_ids_in_session", _current)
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
    )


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
        "tool_ids": None,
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
        "tool_ids": None,
        "kb_ids": None,
        "skill_ids": None,
        "artifact_ids": ["artifact-new"],
        "preserve_existing_tool_sources": True,
        "add_artifact_ids": True,
    }
