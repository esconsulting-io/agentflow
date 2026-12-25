"""Characterization tests for SQL text built in framework.services (QRY-5).

Each statement below used to be assembled from runtime fragments. These tests pin the exact
SQL text and binds so that the switch to fixed statements and allowlisted clauses stays
behaviour-preserving, and that unknown identifiers never reach SQL text.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest


class _RecordingSession:
    def __init__(self, result: Any = None) -> None:
        self.statements: list[tuple[str, Any]] = []
        self._result = result if result is not None else Mock()

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.statements.append((str(statement), params))
        return self._result

    async def commit(self) -> None:
        return None

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield


def _database_for(session: _RecordingSession) -> Any:
    @asynccontextmanager
    async def factory():
        yield session

    return SimpleNamespace(async_session_factory=factory)


# --- brand_profile_service -------------------------------------------------------------------


async def test_brand_profile_update_uses_allowlisted_set_clauses_and_binds_values():
    from agentflow_core.first_party.brand import brand_profile_service as profile

    session = _RecordingSession()
    with (
        patch.object(profile, "validate_brand_rendering"),
        patch.object(profile, "get_database", AsyncMock(return_value=_database_for(session))),
        patch.object(profile, "get_brand_profile", AsyncMock(return_value={})),
    ):
        await profile.update_brand_profile(
            {"company_name": "Athens Cycle", "colors": [{"role": "key", "hex": "#123456"}]},
            updated_by="user-1",
            _render=False,
        )

    [(sql, params)] = session.statements
    assert sql == (
        "UPDATE brand_profile SET company_name = :v_company_name, colors = CAST(:v_colors AS JSONB), "
        "updated_by_user_id = :updated_by, updated_at = NOW() WHERE id = CAST(:id AS UUID)"
    )
    assert params["v_company_name"] == "Athens Cycle"
    assert params["v_colors"] == '[{"role": "key", "hex": "#123456"}]'
    assert params["updated_by"] == "user-1"


async def test_brand_profile_update_rejects_unknown_column_before_any_sql():
    from agentflow_core.first_party.brand import brand_profile_service as profile

    database = AsyncMock()
    with (
        patch.object(profile, "validate_brand_rendering"),
        patch.object(profile, "get_database", database),
        pytest.raises(ValueError, match="Unknown brand_profile fields"),
    ):
        await profile.update_brand_profile({"company_name = 'x'; --": "x"}, updated_by=None)
    database.assert_not_awaited()


async def test_brand_profile_reset_writes_every_column_from_fixed_clauses():
    from agentflow_core.first_party.brand import brand_profile_service as profile

    session = _RecordingSession()
    with (
        patch.object(profile, "validate_brand_rendering"),
        patch.object(profile, "get_database", AsyncMock(return_value=_database_for(session))),
        patch.object(profile, "get_brand_profile", AsyncMock(return_value={})),
        patch.object(profile, "render_and_persist_brand_skill", AsyncMock()),
    ):
        await profile.reset_brand_profile(updated_by=None)

    [(sql, params)] = session.statements
    expected_clauses = [
        f"{column} = CAST(:v_{column} AS JSONB)" if column in profile._JSONB_FIELDS else f"{column} = NULL"
        for column in profile.BRAND_PROFILE_FIELDS
    ]
    assert sql == (
        f"UPDATE brand_profile SET {', '.join(expected_clauses)}, updated_by_user_id = :updated_by, "
        "updated_at = NOW() WHERE id = CAST(:id AS UUID)"
    )
    assert {key for key in params if key.startswith("v_")} == {f"v_{column}" for column in profile._JSONB_FIELDS}


# --- agent_resource_tool_requirements --------------------------------------------------------


class _CatalogSession(_RecordingSession):
    """Answers catalog reads from in-memory rows, keyed by the table the statement reads."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__()
        self._rows = rows

    async def execute(self, statement: Any, params: Any = None) -> Any:
        await super().execute(statement, params)
        table = re.search(r"FROM (\w+)", str(statement)).group(1)
        return Mock(mappings=Mock(return_value=Mock(all=Mock(return_value=self._rows[table]))))


async def test_lock_catalog_resource_assignments_reads_each_kind_and_its_dependencies_under_share():
    from agentflow_core.catalog import agent_resource_tool_requirements as requirements

    session = _CatalogSession(
        {
            "skills": [
                {
                    "id": "skill-1",
                    "name": "writer",
                    "live": True,
                    "required_tools": [],
                    "required_artifacts": ["report"],
                    "required_skills": [],
                }
            ],
            "artifacts": [{"id": "artifact-1", "name": "chart", "is_active": True}],
        }
    )
    with patch.object(requirements, "resource_dependencies", return_value={}):
        await requirements.lock_catalog_resource_assignments(
            session, skill_ids=["skill-1"], artifact_ids=["artifact-1"]
        )

    assert session.statements == [
        (
            "SELECT id::text, name, archived_at IS NULL AS live, required_tools, required_artifacts, required_skills "
            "FROM skills WHERE id = ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL ORDER BY id FOR SHARE",
            {"ids": ["skill-1"]},
        ),
        (
            "SELECT id::text, name, (archived_at IS NULL) AS is_active FROM artifacts "
            "WHERE id = ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL ORDER BY id FOR SHARE",
            {"ids": ["artifact-1"]},
        ),
        (
            "SELECT name, (archived_at IS NULL) AS is_active FROM artifacts "
            "WHERE name = ANY(CAST(:names AS text[])) ORDER BY name FOR SHARE",
            {"names": ["report"]},
        ),
    ]


# --- tool_service ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("for_update", "expected"),
    [
        (False, "SELECT * FROM tools WHERE id = :tool_id"),
        (True, "SELECT * FROM tools WHERE id = :tool_id FOR UPDATE"),
    ],
)
async def test_get_tool_statement_is_fixed_per_lock_mode(for_update: bool, expected: str):
    from agentflow_core.tools.tool_service import ToolService

    session = _RecordingSession(result=Mock(fetchone=Mock(return_value=None)))
    tool_id = "00000000-0000-0000-0000-000000000001"
    assert await ToolService._get_tool_in_session(session, tool_id, for_update=for_update) is None
    assert session.statements == [(expected, {"tool_id": tool_id})]


@pytest.mark.parametrize(
    ("include_archived", "expected"),
    [
        (True, "SELECT * FROM tools WHERE name = :name"),
        (False, "SELECT * FROM tools WHERE name = :name AND available = true AND archived_at IS NULL"),
    ],
)
async def test_get_tool_by_name_statement_is_fixed_per_mode(include_archived: bool, expected: str):
    from agentflow_core.tools.tool_service import ToolService

    session = _RecordingSession(result=Mock(fetchone=Mock(return_value=None)))
    assert await ToolService._get_tool_by_name_in_session(session, "x", include_archived=include_archived) is None
    assert session.statements == [(expected, {"name": "x"})]


@pytest.mark.parametrize(
    ("include_system", "where"),
    [
        (True, "available = true AND archived_at IS NULL"),
        (False, "available = true AND archived_at IS NULL AND source <> 'system'"),
    ],
)
async def test_list_tools_statement_is_fixed_per_mode(include_system: bool, where: str):
    from agentflow_core.tools import tool_service

    session = _RecordingSession(result=Mock(fetchall=Mock(return_value=[])))
    with patch.object(tool_service, "get_database", AsyncMock()):
        rows = await tool_service.ToolService.list_tools(include_system, limit=5, session=session)
    assert rows == []
    assert session.statements == [
        (f"SELECT * FROM tools WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :limit", {"limit": 5})
    ]


# --- catalog_ownership_activation ------------------------------------


@pytest.mark.parametrize(("kind", "table"), [("skill", "skills"), ("artifact_type", "artifacts")])
async def test_guard_owned_catalog_write_probes_the_kind_table(kind: str, table: str):
    from agentflow_core.catalog_authoring import catalog_ownership_activation as activation

    session = _RecordingSession(result=Mock(first=Mock(return_value=None)))
    with (
        patch.object(
            activation, "lock_catalog_ownership_state", AsyncMock(return_value=SimpleNamespace(state="active"))
        ),
        patch.object(activation, "catalog_owners", AsyncMock(return_value={})),
    ):
        await activation.guard_owned_catalog_write(session, kind, "resource-1")
    assert session.statements == [(f"SELECT 1 FROM {table} WHERE id=CAST(:id AS uuid)", {"id": "resource-1"})]
