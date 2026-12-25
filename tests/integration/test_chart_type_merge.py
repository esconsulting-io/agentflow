"""A tenant that saved per-type charts keeps them once every chart is one ``chart`` artifact with a ``kind``.

Real PostgreSQL tenant at the schema head. The tenant is bootstrapped, then given what a pre-merge tenant holds:
the ``bar_chart`` and ``line_chart`` catalog rows and grants, a saved bar chart, a combined ``chart`` without
``kind``, presentation markers naming the retired type and skills requiring it. Migration 0390 then runs on that
database and the tenant boots again, as a deploy does.
"""

from __future__ import annotations

import importlib
import json
from typing import Any
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.artifacts import compute_artifact_preview
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.specs import normalize_artifact_content
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import SkillModel
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0390_merge_chart_types_into_chart")
_OWNER = canonical_test_user_id("auth0|chart-owner")
_BAR_ID = "art_barchart0001"
_COMBO_ID = "art_combochart01"
_DRAFT_ID = "art_bardraft0001"
_BAR_CONTENT = {
    "title": "Deals by stage",
    "label_key": "stage",
    "series": [{"key": "count", "label": "Deals"}],
    "horizontal": True,
    "dataset": {
        "rows": [{"stage": "Open", "count": 12}, {"stage": "Won", "count": 8}],
        "columns": [{"name": "stage", "type_family": None}, {"name": "count", "type_family": None}],
        "total_rows": 2,
        "truncated": False,
    },
}
_COMBO_CONTENT = {
    "title": "Revenue and target",
    "unit": None,
    "categories": ["Jan", "Feb"],
    "series": [
        {"name": "Revenue", "type": "bar", "data": [10, 12]},
        {"name": "Target", "type": "line", "data": [11, 11]},
    ],
    "stacked": False,
}


async def _rows(statement: str, **params: Any) -> list[Any]:
    async with (await get_database()).async_session_factory() as session:
        return list((await session.execute(sa.text(statement), params)).all())


def _seed_then_migrate(connection: sa.Connection, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    chart_id = connection.execute(sa.text("SELECT id FROM artifacts WHERE name = 'chart' AND is_active")).scalar_one()
    copied = [
        column["name"]
        for column in sa.inspect(connection).get_columns("artifacts")
        if column["name"] not in {"id", "name", "label"}
    ]
    for name, artifact_id in world["retired_ids"].items():
        connection.execute(
            sa.text(
                f"INSERT INTO artifacts (id, name, label, {', '.join(copied)}) "
                f"SELECT :id, :name, :name, {', '.join(copied)} FROM artifacts WHERE id = :chart_id"
            ),
            {"id": artifact_id, "name": name, "chart_id": chart_id},
        )
    # Recreate a tenant where only Main already had the combined chart grant.
    connection.execute(
        sa.text("DELETE FROM agent_artifacts WHERE agent_id = :agent AND artifact_id = :chart"),
        {"agent": world["other"], "chart": chart_id},
    )
    grants = [
        (world["main"], "bar_chart", True, "system_default"),
        (world["main"], "line_chart", True, "system_default"),
        (world["other"], "line_chart", False, "user"),
        (world["other"], "bar_chart", True, "user"),
    ]
    for agent_id, name, active, source in grants:
        connection.execute(
            sa.text(
                "INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source) "
                "VALUES (:agent_id, :artifact_id, :active, :source)"
            ),
            {"agent_id": agent_id, "artifact_id": world["retired_ids"][name], "active": active, "source": source},
        )
    for artifact_id, artifact_type, content in (
        (_BAR_ID, "bar_chart", _BAR_CONTENT),
        (_COMBO_ID, "chart", _COMBO_CONTENT),
    ):
        connection.execute(
            sa.text(
                "INSERT INTO artifact_instances "
                "(id, conversation_id, artifact_type, content, state, created_by_part_id) "
                "VALUES (:id, :conversation_id, :type, CAST(:content AS jsonb), "
                '\'{"stream_status": "complete"}\'::jsonb, :part_id)'
            ),
            {
                "id": artifact_id,
                "conversation_id": world["conversation_id"],
                "type": artifact_type,
                "content": json.dumps(content),
                "part_id": f"{world['conversation_id']}-user",
            },
        )
    # A draft revision of the saved bar chart, based on its current content.
    connection.execute(
        sa.text(
            "INSERT INTO artifact_instances (id, conversation_id, artifact_type, content, state, created_by_part_id, "
            "draft_owner_call_id, draft_of_artifact_id, draft_base_content_hash) "
            "VALUES (:id, :conversation_id, 'bar_chart', CAST(:content AS jsonb), "
            "'{\"stream_status\": \"complete\"}'::jsonb, :part_id, 'call_draft_chart', :of, :base)"
        ),
        {
            "id": _DRAFT_ID,
            "conversation_id": world["conversation_id"],
            "content": json.dumps({**_BAR_CONTENT, "title": "Draft"}),
            "part_id": f"{world['conversation_id']}-user",
            "of": _BAR_ID,
            "base": canonical_json_hash(_BAR_CONTENT),
        },
    )
    monkeypatch.setattr(_MIGRATION, "op", Operations(MigrationContext.configure(connection)))
    _MIGRATION.upgrade()


async def test_saved_per_type_charts_become_chart_kinds_with_their_markers_grants_and_requirements(
    _legacy_lifecycle_database, processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a saved bar chart or a combined chart without ``kind`` is not a valid ``chart`` afterwards, a
    marker or tool result still names the retired type, an agent's grant is lost or overrides its existing chart
    grant, a retired catalog row stays active, a skill still requires a retired type, a draft revision based on the
    saved chart is left on its pre-migration content hash, or the migrated chart cannot be edited through the
    artifact service."""
    db = await get_database()
    await bootstrap_tenant(db)
    agents = dict(await _rows("SELECT name, id FROM agents WHERE is_active ORDER BY name"))
    main = agents.pop("MainAgent")
    other = agents.pop("ResearchAgent")
    conversation = await ConversationService.create_conversation(
        title="stored charts", owner_user_id=_OWNER, agent_id=main
    )
    part = {"conversation_id": conversation.id, "status": "completed"}
    text = (
        f'Deals: <artifact-marker type="bar_chart" id="{_BAR_ID}" stream_status="complete" '
        f'has_renderable_payload="true" /> Earlier: [artifact:bar_chart:{_BAR_ID}] '
        f'<artifact-marker type="chart" id="{_COMBO_ID}" stream_status="complete" has_renderable_payload="true" />'
    )
    await insert_historical_conversation_parts(
        ConversationPartData(id=f"{conversation.id}-user", part_type="user", content="Chart it", seq=1, **part),
        ConversationPartData(
            id=f"{conversation.id}-text",
            part_type="agent_text",
            content=text,
            call_id="stored_root",
            root_call_id="stored_root",
            seq=2,
            **part,
        ),
        ConversationPartData(
            id=f"{conversation.id}-response",
            part_type="tool_response",
            tool_name="create_artifact",
            output_data={"artifact_type": "bar_chart", "id": _BAR_ID},
            call_id="call_stored_chart",
            parent_call_id="stored_root",
            root_call_id="stored_root",
            seq=3,
            **part,
        ),
    )
    suffix = uuid.uuid4().hex[:12]
    skill_ids = {"retired": uuid.uuid4(), "both": uuid.uuid4()}
    async with db.async_session_factory() as session:
        session.add_all(
            SkillModel(
                id=skill_ids[key],
                name=f"charts-{key}-{suffix}",
                description="Saved tenant workflow",
                body="Draw the pipeline.",
                frontmatter={},
                required_artifacts=required,
                archived_at=None,
                available=True,
                revision=2,
            )
            for key, required in (("retired", ["bar_chart", "line_chart"]), ("both", ["chart", "bar_chart"]))
        )
        await session.commit()
    world = {
        "main": main,
        "other": other,
        "conversation_id": conversation.id,
        "retired_ids": {"bar_chart": uuid.uuid4(), "line_chart": uuid.uuid4()},
    }
    async with db.engine.begin() as connection:
        await connection.run_sync(_seed_then_migrate, world, monkeypatch)
    await bootstrap_tenant(db)

    artifacts = {
        artifact.id: artifact for artifact in await ArtifactService.get_artifacts_by_conversation(conversation.id)
    }
    assert {artifact.artifact_type for artifact in artifacts.values()} == {"chart"}
    assert artifacts[_BAR_ID].content == {**_BAR_CONTENT, "kind": "bar"}
    assert artifacts[_COMBO_ID].content == {**_COMBO_CONTENT, "kind": "combo"}
    for artifact in artifacts.values():
        assert normalize_artifact_content("chart", artifact.content)["kind"] == artifact.content["kind"]
    assert compute_artifact_preview("chart", artifacts[_BAR_ID].content)["kind"] == "bar"
    ((draft_type, draft_kind, draft_base),) = await _rows(
        "SELECT artifact_type, content->>'kind', draft_base_content_hash FROM artifact_instances WHERE id = :id",
        id=_DRAFT_ID,
    )
    assert (draft_type, draft_kind) == ("chart", "bar")
    assert draft_base == canonical_json_hash(artifacts[_BAR_ID].content)

    revised = await ArtifactService.update_artifact_content_for_user(
        _BAR_ID, {**artifacts[_BAR_ID].content, "title": "Deals by stage, revised"}, f"{conversation.id}-text", _OWNER
    )
    assert revised is not None
    assert revised.content == {**_BAR_CONTENT, "kind": "bar", "title": "Deals by stage, revised"}

    parts = {
        stored.id.removeprefix(f"{conversation.id}-"): stored
        for stored in await ConversationService.get_conversation_parts(conversation.id, limit=None)
    }
    assert parts["text"].content == text.replace("bar_chart", "chart")
    assert parts["response"].output_data == {"artifact_type": "chart", "id": _BAR_ID}

    grants = {
        (row.agent_id, row.name): (row.assignment_source, row.is_active)
        for row in await _rows(
            "SELECT g.agent_id, r.name, g.assignment_source, g.is_active FROM agent_artifacts g "
            "JOIN artifacts r ON r.id = g.artifact_id "
            "WHERE r.name IN ('chart', 'bar_chart', 'line_chart') AND g.agent_id IN (:main, :other)",
            main=main,
            other=other,
        )
    }
    assert grants == {(main, "chart"): ("system_default", True), (other, "chart"): ("user", True)}
    assert await _rows("SELECT name FROM artifacts WHERE name IN ('bar_chart', 'line_chart') AND is_active") == []

    skills = {
        row.id: (row.required_artifacts, row.revision)
        for row in await _rows(
            "SELECT id, required_artifacts, revision FROM skills WHERE id = ANY(CAST(:ids AS uuid[]))",
            ids=[str(skill_id) for skill_id in skill_ids.values()],
        )
    }
    assert skills == {skill_ids["retired"]: (["chart"], 3), skill_ids["both"]: (["chart"], 3)}
