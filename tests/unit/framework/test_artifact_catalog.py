"""Unit tests for the DB-backed artifact catalog helpers."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from framework.artifacts.catalog import (
    Artifact,
    derive_status,
    get_artifact,
    list_artifact_names,
    list_artifacts,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _artifact_row(
    *,
    artifact_id: str,
    name: str,
    label: str,
    default_status: str = "Draft",
    actions: dict[str, str | None] | None = None,
    requires_review: bool = False,
    review_resolves_on: tuple[str, ...] = (),
    supports_streaming: bool = True,
    display_mode: str = "panel",
    summarizer_name: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        _mapping={
            "id": artifact_id,
            "name": name,
            "description": f"{label} description",
            "label": label,
            "icon": "article",
            "body": f"{label} body",
            "default_status": default_status,
            "in_progress_status": "Streaming",
            "actions": actions if actions is not None else {},
            "requires_review": requires_review,
            "review_resolves_on": review_resolves_on,
            "supports_streaming": supports_streaming,
            "display_mode": display_mode,
            "summarizer_name": summarizer_name,
            "render_spec": None,
            "example_content": None,
            "mdx_source": None,
            "example_data": None,
            "available": True,
            "is_active": True,
            "created_by_user_id": None,
            "created_at": None,
            "updated_at": None,
        }
    )


class _FakeResult:
    def __init__(
        self,
        *,
        rows: list[SimpleNamespace] | None = None,
        first_row: SimpleNamespace | None = None,
    ) -> None:
        self._rows = rows or []
        self._first_row = first_row

    def all(self) -> list[SimpleNamespace]:
        return self._rows

    def first(self) -> SimpleNamespace | None:
        return self._first_row


@dataclass
class _SqlCapture:
    statement: str
    params: dict[str, Any] | None


class _FakeSession:
    def __init__(self, result: _FakeResult, *, ownership_owners: dict[str, Any] | None = None) -> None:
        self.result = result
        self.ownership_owners = ownership_owners
        self.executed: list[_SqlCapture] = []

    async def execute(self, statement, params: dict[str, Any] | None = None) -> _FakeResult:
        self.executed.append(_SqlCapture(statement=str(statement), params=params))
        if params is not None and "ids" in params:
            rows = self.result._rows or ([self.result._first_row] if self.result._first_row else [])
            owners = {
                (row._mapping["id"] if hasattr(row, "_mapping") else row[0]): (
                    row._mapping.get("owner_scope") if hasattr(row, "_mapping") else row[2]
                )
                for row in rows
            }
            if self.ownership_owners is not None:
                owners = self.ownership_owners
            result = SimpleNamespace(
                all=lambda: [
                    {"id": id, "owner_scope": owners[id], "receipts": []} for id in params["ids"] if id in owners
                ]
            )
            return SimpleNamespace(mappings=lambda: result)
        return self.result


class _FakeSessionContext:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    async def __aenter__(self) -> _FakeSession:
        return self.session

    async def __aexit__(self, *_args) -> bool:
        return False


class _FakeDb:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def async_session_factory(self) -> _FakeSessionContext:
        return _FakeSessionContext(self._session)


class TestDeriveStatus:
    def test_returns_default_when_no_truthy_actions(self) -> None:
        spec = Artifact(
            id="a1",
            name="draft_task",
            description="",
            label="Task",
            icon="checklist",
            body="",
            default_status="Draft",
            in_progress_status="Composing",
            actions={"created": "created_at", "deleted": "deleted_at"},
        )

        assert derive_status(spec, {"created": False, "deleted": False}) == "Draft"
        assert derive_status(spec, {}) == "Draft"

    def test_last_declared_action_wins_when_multiple_flags_truthy(self) -> None:
        spec = Artifact(
            id="a1",
            name="draft_task",
            description="",
            label="Task",
            icon="checklist",
            body="",
            default_status="Draft",
            in_progress_status="Composing",
            actions={"created": "created_at", "deleted": "deleted_at"},
        )

        # ``deleted`` is declared last and therefore has higher priority.
        assert derive_status(spec, {"created": True, "deleted": True}) == "deleted"


class TestListArtifacts:
    async def test_saved_custom_form_gets_instance_title_guidance_without_changing_its_schema(self) -> None:
        row = _artifact_row(
            artifact_id="id-membership",
            name="custom_artifact_98705d6be83a40cb8ceafda448265210",
            label="Membership Freeze Form",
        )
        row._mapping["mdx_source"] = '@surface freeze catalog=basic\n\n@root\n<Text id="member">{{/name}}</Text>'
        row._mapping["example_data"] = {"name": "Alex Riviera"}
        original_body = row._mapping["body"]
        artifacts = await list_artifacts(db=_FakeDb(_FakeSession(_FakeResult(rows=[row]))), agent_id="agent-123")
        assert artifacts[0].body.startswith(original_body)
        assert "top-level `title` string" in artifacts[0].body
        assert artifacts[0].example_data == {"name": "Alex Riviera"}
        assert row._mapping["body"] == original_body

    @pytest.mark.asyncio
    async def test_with_agent_id_uses_agent_join_and_scope_intersection(self) -> None:
        session = _FakeSession(
            _FakeResult(
                rows=[
                    _artifact_row(artifact_id="id-report", name="report", label="Report"),
                    _artifact_row(artifact_id="id-calendar", name="calendar", label="Calendar"),
                ]
            )
        )
        db = _FakeDb(session)

        artifacts = await list_artifacts(db=db, agent_id="agent-123", scope=["id-report"])

        assert [artifact.id for artifact in artifacts] == ["id-report"]
        assert session.executed[0].params == {"agent_id": "agent-123"}
        assert "JOIN agent_artifacts" in session.executed[0].statement
        assert "j.is_active = true" in session.executed[0].statement
        assert "a.available = true" in session.executed[0].statement

    @pytest.mark.asyncio
    async def test_without_agent_id_queries_active_catalog(self) -> None:
        from framework.context.tool_context import get_auth_principal, set_auth_principal
        from tests.fixtures.principals import authenticated_principal_fixture

        row = _artifact_row(artifact_id="id-calendar", name="calendar", label="Calendar")
        row._mapping["owner_scope"] = {"provider": "\t", "scope_type": "hq", "scope_id": "owned"}
        owner = {"provider": "external", "scope_type": "hq", "scope_id": "owned"}
        session = _FakeSession(
            _FakeResult(
                rows=[
                    row,
                    _artifact_row(artifact_id="id-report", name="report", label="Report"),
                ]
            ),
            ownership_owners={"id-calendar": owner, "id-report": None},
        )
        db = _FakeDb(session)
        previous = get_auth_principal()
        set_auth_principal(
            authenticated_principal_fixture(
                user_id="catalog-reader",
                tenant_name="tenant-a",
                runtime_provider="external",
                runtime_scope_path=({"provider": "external", "scopeType": "hq", "scopeId": "owned"},),
            )
        )
        try:
            artifacts = await list_artifacts(db=db, agent_id=None, scope=None)
        finally:
            set_auth_principal(previous)

        assert [artifact.name for artifact in artifacts] == ["calendar", "report"]
        assert artifacts[0].owner_scope.model_dump() == owner
        assert artifacts[1].owner_scope is None
        assert len(session.executed) == 2
        assert session.executed[0].params is None
        assert "WHERE is_active = true AND available = true ORDER BY name" in session.executed[0].statement

    @pytest.mark.asyncio
    async def test_scope_empty_list_returns_empty_result(self) -> None:
        session = _FakeSession(
            _FakeResult(rows=[_artifact_row(artifact_id="id-report", name="report", label="Report")])
        )
        db = _FakeDb(session)

        artifacts = await list_artifacts(db=db, agent_id=None, scope=[])

        assert artifacts == []


class TestGetArtifact:
    @pytest.mark.asyncio
    async def test_returns_artifact_when_found_by_name_or_id(self) -> None:
        row = _artifact_row(
            artifact_id="id-report",
            name="report",
            label="HTML Canvas",
            default_status="Ready",
            actions={"viewed": "viewed_at"},
            requires_review=True,
            review_resolves_on=("viewed",),
            supports_streaming=False,
            display_mode="inline",
            summarizer_name="report",
        )
        session = _FakeSession(_FakeResult(first_row=row))
        db = _FakeDb(session)

        artifact = await get_artifact(db=db, id_or_name="report")

        assert artifact is not None
        assert artifact.id == "id-report"
        assert artifact.name == "report"
        assert artifact.actions == {"viewed": "viewed_at"}
        assert artifact.requires_review is True
        assert artifact.review_resolves_on == ("viewed",)
        assert artifact.inline_title == "HTML Canvas"
        assert session.executed[0].params == {"v": "report"}
        assert "(name = :v OR id::text = :v)" in session.executed[0].statement

    @pytest.mark.asyncio
    async def test_can_read_unavailable_artifact_for_admin_lookups(self) -> None:
        row = _artifact_row(artifact_id="id-report", name="report", label="Report")
        session = _FakeSession(_FakeResult(first_row=row))
        db = _FakeDb(session)

        artifact = await get_artifact(
            db=db,
            id_or_name="report",
            include_unavailable=True,
        )

        assert artifact is not None
        assert "is_active = true" in session.executed[0].statement
        assert "available = true" not in session.executed[0].statement
        assert session.executed[0].params == {"v": "report"}

    @pytest.mark.asyncio
    async def test_returns_none_when_not_found(self) -> None:
        session = _FakeSession(_FakeResult(first_row=None))
        db = _FakeDb(session)

        artifact = await get_artifact(db=db, id_or_name="missing")

        assert artifact is None


class TestListArtifactNames:
    """Prompt assembly reads this on every turn, so it must stay a narrow read.

    A fake session is the only seam at unit level, so the query's shape is
    asserted as SQL text. Each clause asserted here is one the query cannot lose
    without a production bug: dropping ``a.available = true`` tells the agent it
    may author a type the tenant switched off, and re-selecting ``body`` /
    ``render_spec`` / ``example_content`` puts the teaching prompt, renderer
    definition and worked example on the wire to read two metadata columns.
    """

    @pytest.mark.asyncio
    async def test_reads_only_id_and_name_of_the_agents_available_assignments(self) -> None:
        session = _FakeSession(_FakeResult(rows=[("id-report", "report", None), ("id-calendar", "calendar", None)]))
        db = _FakeDb(session)

        names = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-123")

        assert names == frozenset({"report", "calendar"})
        statement = " ".join(session.executed[0].statement.split())
        assert statement == (
            "SELECT a.id::text, a.name FROM artifacts a "
            "JOIN agent_artifacts j ON a.id = j.artifact_id "
            "WHERE j.agent_id = :agent_id AND j.is_active = true AND a.is_active = true "
            "AND a.available = true"
        )
        assert session.executed[0].params == {"agent_id": "agent-123"}

    @pytest.mark.asyncio
    async def test_scope_never_reaches_sql_so_the_cached_row_set_stays_reusable(self) -> None:
        """``scope`` is per-request state; the cached entry must outlive it.

        Pushing the allowlist into the query would make the fetched rows answer
        only that one request's narrowing, which is exactly what cannot be
        shared with the next turn.
        """
        session = _FakeSession(_FakeResult(rows=[("id-report", "report", None), ("id-calendar", "calendar", None)]))
        db = _FakeDb(session)

        names = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-123", scope=["id-report"])

        assert names == frozenset({"report"})
        assert "id::text IN" not in session.executed[0].statement
        assert session.executed[0].params == {"agent_id": "agent-123"}

    @pytest.mark.asyncio
    async def test_empty_scope_narrows_to_nothing_instead_of_everything(self) -> None:
        """An empty allowlist grants no artifacts — it must not read as 'unscoped'."""
        session = _FakeSession(_FakeResult(rows=[("id-report", "report", None)]))
        db = _FakeDb(session)

        names = await list_artifact_names(db=db, tenant_id="tenant-a", agent_id="agent-123", scope=[])

        assert names == frozenset()

    @pytest.mark.asyncio
    async def test_scope_cannot_grant_an_artifact_the_agent_is_not_assigned(self) -> None:
        """The allowlist intersects the junction result; it never adds to it."""
        session = _FakeSession(_FakeResult(rows=[("id-report", "report", None)]))
        db = _FakeDb(session)

        names = await list_artifact_names(
            db=db,
            tenant_id="tenant-a",
            agent_id="agent-123",
            scope=["id-report", "id-not-assigned"],
        )

        assert names == frozenset({"report"})
