"""Exercise authored visual XML through the real parser/preparer and artifact store boundary."""

import json

import pytest

from agentflow_core.artifacts.defaults import get_artifact_defaults
from agentflow_core.artifacts.markers import artifact_marker_ids
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.artifacts.writer import _validate_custom_content
from agentflow_core.streaming.artifact_middleware import ArtifactMiddleware


async def test_layout_children_are_artifacts_but_owning_document_children_and_code_are_not(persisted):
    chart = {
        "kind": "combo",
        "title": "Planet scores",
        "categories": ["Saturn", "Jupiter"],
        "series": [{"name": "Score", "type": "bar", "data": [42, 0]}],
    }
    chart_xml = "<chart data='" + json.dumps(chart) + "' />"
    video = {"videoId": "dQw4w9WgXcQ", "title": "Example"}
    document = '<!DOCTYPE html><html><body><chart kind="line" rows="[]" /></body></html>'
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


async def test_chunked_view_opener_is_saved_only_when_complete_with_typed_snapshot(persisted):
    rows = [{"label": "A /> B & C", "value": 0}, {"label": "Other", "value": 42}]
    middleware = ArtifactMiddleware(
        conversation_id="conv_visual_fragment",
        message_id="part_visual_fragment",
        allowed_artifact_types=frozenset({"chart"}),
    )
    xml = (
        "<chart kind='bar' rows='" + json.dumps(rows) + "' label_key='label' "
        'series=\'[{"key":"value","label":"Score"}]\' horizontal=\'true\' />'
    )
    for piece in (xml[:24], xml[24:60], xml[60:-1]):
        assert await middleware.process_chunk(piece) == ""
        assert persisted == []
    output = await middleware.process_chunk(xml[-1:]) + await middleware.flush()
    assert list(artifact_marker_ids(output)) == ["art_visual_0"]
    assert len(persisted) == 1
    assert persisted[0].artifact_type == "chart"
    assert persisted[0].content["kind"] == "bar"
    assert persisted[0].content["dataset"]["rows"] == rows
    assert persisted[0].content["horizontal"] is True
    assert "rows" not in persisted[0].content
    assert "ref" not in persisted[0].content


async def test_unassigned_and_incomplete_visuals_do_not_create_or_leak_artifacts(persisted):
    unassigned = ArtifactMiddleware(
        conversation_id="conv_visual_denied", message_id="part_visual_denied", allowed_artifact_types=frozenset()
    )
    output = await unassigned.process_chunk('<chart data=\'{"categories":["A"]}\' />')
    assert output == ""
    assert unassigned.generation_feedback and "unavailable" in unassigned.generation_feedback
    incomplete = ArtifactMiddleware(
        conversation_id="conv_visual_incomplete",
        message_id="part_visual_incomplete",
        allowed_artifact_types=frozenset({"chart"}),
    )
    assert await incomplete.process_chunk('<chart>{"categories":["A"]}') == ""
    assert await incomplete.flush() == ""
    assert "incomplete" in incomplete.generation_feedback
    assert persisted == []


async def test_streamed_carousel_keeps_three_chart_markers_in_order_across_chunk_boundaries(persisted):
    middleware = ArtifactMiddleware(
        conversation_id="conv_carousel",
        message_id="part_carousel",
        allowed_artifact_types=frozenset({"chart"}),
    )
    charts = [
        {
            "kind": kind,
            "title": title,
            "rows": [{"week": "W1", "count": 3}, {"week": "W2", "count": 7}],
            "label_key": "week",
            "series": [{"key": "count", "label": title}],
        }
        for kind, title in [("line", "Visits"), ("bar", "Orders"), ("line", "Returns")]
    ]
    children = "".join(f"<chart>{json.dumps(chart)}</chart>" for chart in charts)
    text = f"Review\n<carousel>{children}</carousel>\nDone"
    output = "".join([await middleware.process_chunk(text[i : i + 7]) for i in range(0, len(text), 7)])
    output += await middleware.flush()
    assert output.startswith("Review\n<carousel>") and output.endswith("</carousel>\nDone")
    assert [item.content["title"] for item in persisted] == ["Visits", "Orders", "Returns"]
    assert list(artifact_marker_ids(output)) == [item.id for item in persisted]


async def test_packaged_views_accept_their_taught_payload_and_reject_unexpected_actions(persisted):
    views = [item for item in get_artifact_defaults() if item.mdx_source and "MainAgent" in item.default_agents]
    assert {"event_schedule", "message_draft", "record_list"} <= {item.name for item in views}
    for view in views:
        middleware = ArtifactMiddleware(
            conversation_id="conv_views", message_id=f"part_{view.name}", allowed_artifact_types=frozenset({view.name})
        )
        payload = json.loads(view.body.split(f"<{view.name}>")[1].split(f"</{view.name}>")[0])
        xml = f"<{view.name}>{json.dumps(payload)}</{view.name}>"
        output = await middleware.process_chunk(xml) + await middleware.flush()
        assert persisted and persisted[-1].artifact_type == view.name, middleware.generation_feedback
        assert list(artifact_marker_ids(output)) == [persisted[-1].id]
        assert _validate_custom_content(view, persisted[-1].content) == payload
        with pytest.raises(ArtifactContentValidationError):
            _validate_custom_content(view, {**payload, "send": True})


async def test_placement_is_per_result_and_survives_saved_references(persisted, monkeypatch):
    middleware = ArtifactMiddleware(
        conversation_id="conv_placement", message_id="part_placement", allowed_artifact_types=frozenset({"chart"})
    )
    chart = {
        "kind": "line",
        "title": "Weekly signups",
        "rows": [
            {"week": f"W{i}", "count": count} for i, count in enumerate([125, 148, 138, 162, 184, 171, 196, 216], 1)
        ],
        "label_key": "week",
        "series": [{"key": "count", "label": "Signups"}],
    }
    body = json.dumps(chart)
    source = f"""<chart display_mode="inline">{body}</chart>
<chart data='{body}' display_mode="panel" />
<chart>{body}</chart>"""
    output = (
        "".join([await middleware.process_chunk(source[i : i + 9]) for i in range(0, len(source), 9)])
        + await middleware.flush()
    )
    assert list(artifact_marker_ids(output)) == [a.id for a in persisted]
    assert [a.state.get("display_mode") for a in persisted] == ["inline", "panel", None]

    async def lookup(artifact_id):
        return next(record for record in persisted if record.id == artifact_id)

    monkeypatch.setattr("agentflow_core.streaming.artifact_middleware.ArtifactWriter.get_artifact", lookup)
    replay = ArtifactMiddleware(
        conversation_id="conv_placement", message_id="part_replay", allowed_artifact_types=frozenset({"chart"})
    )
    for artifact in persisted:
        assert "display_mode" not in artifact.content
        marker = await replay.process_chunk(f'<artifact ref="{artifact.id}" />')
        assert marker and marker in output


@pytest.mark.parametrize("placement", ['"modal"', "inline", '"panel" display_mode="inline"'])
async def test_invalid_placement_rejects_creation(persisted, placement):
    middleware = ArtifactMiddleware(
        conversation_id="conv_placement", message_id="part_placement", allowed_artifact_types=frozenset({"chart"})
    )
    await middleware.process_chunk(f'<chart display_mode={placement}>{{"kind":"line"}}</chart>')
    await middleware.flush()
    assert not persisted
    assert "display_mode" in middleware.generation_feedback


async def test_streaming_placement_is_present_from_first_marker_through_completion(persisted):
    middleware = ArtifactMiddleware(
        conversation_id="conv_placement",
        message_id="part_placement",
        allowed_artifact_types=frozenset({"report"}),
        force_streaming_artifact_types={"report"},
    )
    opening = await middleware.process_chunk('<report display_mode="inline">')
    assert 'display_mode="inline"' in opening
    assert persisted[0].state["display_mode"] == "inline"
    done = (
        await middleware.process_chunk("<title>Sales</title><content>Weekly revenue increased.</content></report>")
        + await middleware.flush()
    )
    assert 'stream_status="complete"' in done
    assert 'display_mode="inline"' in done
    assert persisted[0].state["display_mode"] == "inline"
