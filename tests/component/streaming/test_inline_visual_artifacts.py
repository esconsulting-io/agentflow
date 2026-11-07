"""Exercise authored visual XML through the real parser/preparer and artifact store boundary."""

from copy import deepcopy
import json

import pytest

from framework.artifacts.defaults import load_artifact_defaults
from framework.artifacts.json_contract import canonical_json_hash
from framework.artifacts.markers import artifact_marker_ids
from framework.artifacts.specs import normalize_artifact_content
from framework.database.base import ArtifactData
from framework.streaming.artifact_middleware import ArtifactMiddleware, ArtifactService

pytestmark = [pytest.mark.core, pytest.mark.unit]


@pytest.fixture
def persisted(monkeypatch):
    load_artifact_defaults()
    records = []

    async def create(**kwargs):
        record = ArtifactData(
            id=f"art_visual_{len(records)}",
            conversation_id=kwargs["conversation_id"],
            artifact_type=kwargs["artifact_type"],
            content=(
                normalize_artifact_content(kwargs["artifact_type"], deepcopy(kwargs["content"]))
                if kwargs.get("validate_content", True)
                else deepcopy(kwargs["content"])
            ),
            state=deepcopy(kwargs["state"]),
            created_by_part_id=kwargs["created_by_part_id"],
        )
        records.append(record)
        return record

    async def update(*, artifact_id, content, state, **_kwargs):
        record = next(record for record in records if record.id == artifact_id)
        record.content = normalize_artifact_content(record.artifact_type, deepcopy(content), previous=record.content)
        record.state.update(state)
        return record

    monkeypatch.setattr(ArtifactService, "create_artifact_with_context", create)
    monkeypatch.setattr(ArtifactService, "create_artifact", create)
    monkeypatch.setattr(ArtifactService, "update_artifact_content_state_with_context", update)
    return records


@pytest.mark.asyncio
async def test_layout_children_are_artifacts_but_owning_document_children_and_code_are_not(persisted):
    chart = {
        "title": "Planet scores",
        "categories": ["Saturn", "Jupiter"],
        "series": [{"name": "Score", "type": "bar", "data": [42, 0]}],
    }
    chart_xml = "<chart data='" + json.dumps(chart) + "' />"
    video = {"videoId": "dQw4w9WgXcQ", "title": "Example"}
    document = '<!DOCTYPE html><html><body><line_chart rows="[]" /></body></html>'
    middleware = ArtifactMiddleware(
        conversation_id="conv_visual_layout",
        message_id="part_visual_layout",
        allowed_artifact_types=frozenset({"chart", "youtube_video", "magazine"}),
    )
    text = (
        f"<split>{chart_xml}<youtube_video>{json.dumps(video)}</youtube_video></split>"
        f'<cite type="web" url="https://example.test" />'
        f"<magazine>{document}</magazine>\n```xml\n{chart_xml}\n```"
    )
    output = await middleware.process_chunk(text) + await middleware.flush()
    assert [record.artifact_type for record in persisted] == ["chart", "youtube_video", "magazine"]
    assert persisted[0].content["title"] == chart["title"]
    assert persisted[0].content["categories"] == chart["categories"]
    assert persisted[0].content["series"] == chart["series"]
    assert persisted[1].content["videoId"] == video["videoId"]
    assert persisted[1].content["title"] == video["title"]
    assert persisted[2].content["html"] == document
    assert list(artifact_marker_ids(output)) == [record.id for record in persisted]
    assert output.startswith('<split><artifact-marker type="chart"')
    assert '</split><cite type="web" url="https://example.test" />' in output
    assert output.endswith(f"```xml\n{chart_xml}\n```")
    assert all(record.state["stream_status"] == "complete" for record in persisted)
    snapshots = [event for event in middleware.drain_live_stream_payloads() if "content" in event]
    assert [event["artifact_id"] for event in snapshots] == [record.id for record in persisted[:2]]


@pytest.mark.asyncio
async def test_chunked_view_opener_is_saved_only_when_complete_with_typed_snapshot(persisted):
    rows = [{"label": "A /> B & C", "value": 0}, {"label": "Other", "value": 42}]
    middleware = ArtifactMiddleware(
        conversation_id="conv_visual_fragment",
        message_id="part_visual_fragment",
        allowed_artifact_types=frozenset({"bar_chart"}),
    )
    xml = (
        "<bar_chart rows='" + json.dumps(rows) + "' label_key='label' "
        'series=\'[{"key":"value","label":"Score"}]\' horizontal=\'true\' />'
    )
    for piece in (xml[:24], xml[24:60], xml[60:-1]):
        assert await middleware.process_chunk(piece) == ""
        assert persisted == []
    output = await middleware.process_chunk(xml[-1:]) + await middleware.flush()
    assert list(artifact_marker_ids(output)) == ["art_visual_0"]
    assert len(persisted) == 1
    assert persisted[0].content["dataset"]["rows"] == rows
    assert persisted[0].content["horizontal"] is True
    assert "rows" not in persisted[0].content
    assert "ref" not in persisted[0].content


@pytest.mark.asyncio
async def test_unassigned_and_incomplete_visuals_do_not_create_or_leak_artifacts(persisted):
    unassigned = ArtifactMiddleware(
        conversation_id="conv_visual_denied", message_id="part_visual_denied", allowed_artifact_types=frozenset()
    )
    output = await unassigned.process_chunk('<chart data=\'{"categories":["A"]}\' />')
    assert "not enabled for this agent" in output
    assert "artifact-marker" not in output
    incomplete = ArtifactMiddleware(
        conversation_id="conv_visual_incomplete",
        message_id="part_visual_incomplete",
        allowed_artifact_types=frozenset({"chart"}),
    )
    assert await incomplete.process_chunk('<chart>{"categories":["A"]}') == ""
    assert await incomplete.flush() == ""
    assert "incomplete" in incomplete.generation_feedback
    assert persisted == []


@pytest.mark.asyncio
async def test_xml_presentation_revision_reuses_owned_snapshot_with_exact_content_fence(persisted, monkeypatch):
    middleware = ArtifactMiddleware(
        conversation_id="conv_visual_revision",
        message_id="part_visual_revision",
        allowed_artifact_types=frozenset({"bar_chart"}),
    )
    await middleware.process_chunk(
        '<bar_chart rows=\'[{"label":"A","value":0},{"label":"B","value":42}]\' '
        'label_key="label" series=\'[{"key":"value","label":"Score"}]\' />'
    )
    assert len(persisted) == 1
    saved = persisted[0]
    original_snapshot = deepcopy(saved.content["dataset"])
    original_hash = canonical_json_hash(saved.content)
    lookups = []
    updates = []
    update = ArtifactService.update_artifact_content_state_with_context

    async def owned_lookup(artifact_id):
        lookups.append(artifact_id)
        return saved if artifact_id == saved.id else None

    async def captured_update(**kwargs):
        assert kwargs["expected_content_hash"] == canonical_json_hash(saved.content)
        updates.append(deepcopy(kwargs))
        return await update(**kwargs)

    monkeypatch.setattr(ArtifactService, "get_artifact_for_write", owned_lookup)
    monkeypatch.setattr(ArtifactService, "update_artifact_content_state_with_context", captured_update)
    revision = (
        f'<bar_chart id="{saved.id}">'
        '{"label_key":"label","series":[{"key":"value","label":"Score"}],"horizontal":true}'
        "</bar_chart>"
    )
    output = await middleware.process_chunk(revision)
    assert artifact_marker_ids(output) == [saved.id]
    assert lookups == [saved.id]
    assert len(updates) == 1
    assert updates[0]["expected_content_hash"] == original_hash
    assert saved.content["dataset"] == original_snapshot
    assert saved.content["horizontal"] is True
    assert len(persisted) == 1

    async def forbidden_resolution(*_args, **_kwargs):
        pytest.fail("A refused revision must not resolve a dataset")

    monkeypatch.setattr("framework.artifacts.authored_content.resolve_dataset", forbidden_resolution)
    rows = [{"label": "New", "value": 7}]
    for conversation_id, name, artifact_id, source in (
        ("conv_foreign_revision", "bar_chart", saved.id, {"rows": rows}),
        (middleware.conversation_id, "line_chart", saved.id, {"rows": rows}),
        (middleware.conversation_id, "bar_chart", "art_unknown", {"rows": rows}),
        (middleware.conversation_id, "bar_chart", "art_unknown", {"ref": "cr_0123456789ab"}),
    ):
        refused = ArtifactMiddleware(
            conversation_id=conversation_id,
            message_id="part_refused_revision",
            allowed_artifact_types=frozenset({name}),
        )
        content = {**source, "label_key": "label", "series": [{"key": "value", "label": "Score"}]}
        attempted = f'<{name} id="{artifact_id}">{json.dumps(content)}</{name}>'
        assert await refused.process_chunk(attempted) == ""
        assert "revision ID is not available" in refused.generation_feedback
    assert lookups == [saved.id, saved.id, saved.id, "art_unknown", "art_unknown"]
    assert len(updates) == 1
    assert len(persisted) == 1
    assert saved.content["dataset"] == original_snapshot
