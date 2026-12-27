"""Protect native chart validation and exports from silently shipping stale or empty charts."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.artifacts.html_charts import html_chart_source_hash
from agentflow_core.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from agentflow_core.attachments.html_chart_export import html_canvas_export_source


def source(data=None):
    spec = {"type": "bar", "categories": ["Q1", "Q2"], "series": [{"name": "USD", "data": data or [100, 150]}]}
    return f"<html><body><figure data-chart='{json.dumps(spec)}'></figure></body></html>"


@pytest.mark.parametrize(
    "html, message",
    [
        (source([100]), "match the number of categories"),
        (source([True, 150]), "finite numbers"),
        (source([10**400, 150]), "finite numbers"),
        (
            '<figure data-chart=\'{"type":"bar","rows":[{"label":"Q1","value":100}],'
            '"series":[{"key":"value","label":"Revenue"}],"options":{}}\'></figure>',
            "without Apex options",
        ),
        ('<figure data-chart="bad"></figure>', "valid chart JSON"),
        ('<figure data-artifact="other"></figure>', "single artifact ID"),
        ('<figure data-artifact="art_a" data-chart="{}"></figure>', "no data-chart"),
        ('<figure data-artifact="art_a"></figure>' * 8 + source(), "at most 8"),
        (source().replace("</figure>", "<svg></svg></figure>"), "empty figure"),
    ],
)
def test_invalid_chart_cannot_be_persisted(html, message):
    with pytest.raises(HtmlValidationError, match=message):
        validate_html_canvas_document(html)


@pytest.mark.parametrize("points,series_count", [(2001, 1), (1, 9)])
def test_category_chart_rejects_data_above_the_native_rendering_budget(points, series_count):
    spec = {
        "type": "bar",
        "categories": [str(index) for index in range(points)],
        "series": [{"name": str(index), "data": [1] * points} for index in range(series_count)],
    }
    html = f"<figure data-chart='{json.dumps(spec)}'></figure>"
    with pytest.raises(HtmlValidationError, match="at most"):
        validate_html_canvas_document(html)


def test_category_chart_accepts_the_native_rendering_budget():
    spec = {
        "type": "line",
        "categories": [str(index) for index in range(2000)],
        "series": [{"name": str(index), "data": [None] + [1] * 1999} for index in range(8)],
    }
    validate_html_canvas_document(f"<figure data-chart='{json.dumps(spec)}'></figure>")


async def test_export_requires_current_source_and_conversation_bound_capture():
    html = source()
    validate_html_canvas_document(html)
    capture = {"source_hash": html_chart_source_hash(html), "renderer_version": 5, "file_id": "file_capture"}
    rendered = b'<html><body><img alt="Revenue" src="data:image/svg+xml,%3Csvg%3E%3C/svg%3E"></body></html>'
    with (
        patch(
            "agentflow_core.attachments.get_attachment_metadata",
            new=AsyncMock(return_value={"conversation_id": "conv_1", "file_type": ".html"}),
        ) as metadata,
        patch("agentflow_core.attachments.fetch_attachment_bytes", new=AsyncMock(return_value=rendered)) as fetch,
    ):
        assert (
            await html_canvas_export_source(html, {"html_chart_export": capture}, conversation_id="conv_1", tenant="t")
            == rendered.decode()
        )
        with pytest.raises(ValueError, match="wait for its charts"):
            await html_canvas_export_source(
                source([100, 250]), {"html_chart_export": capture}, conversation_id="conv_1", tenant="t"
            )
        with pytest.raises(ValueError, match="wait for its charts"):
            await html_canvas_export_source(
                html, {"html_chart_export": {**capture, "renderer_version": 4}}, conversation_id="conv_1", tenant="t"
            )
        assert fetch.await_count == 1
        metadata.return_value = {"conversation_id": "another", "file_type": ".html"}
        with pytest.raises(ValueError, match="unavailable in this conversation"):
            await html_canvas_export_source(html, {"html_chart_export": capture}, conversation_id="conv_1", tenant="t")
        assert fetch.await_count == 1
        metadata.return_value = {"conversation_id": "conv_1", "file_type": ".html"}
        fetch.return_value = html.encode()
        with pytest.raises(ValueError, match="unrendered chart slots"):
            await html_canvas_export_source(html, {"html_chart_export": capture}, conversation_id="conv_1", tenant="t")


async def test_late_browser_capture_cannot_replace_export_for_newer_source(monkeypatch):
    from types import SimpleNamespace

    from agentflow_core.artifacts import artifact_service as module
    from agentflow_core.database.base import ArtifactContentConflict

    html = source()
    artifact = SimpleNamespace(
        id="art_1", artifact_type="html_canvas", content={"html": html}, conversation_id="conv_1", draft=None
    )
    db = SimpleNamespace(
        get_artifact=AsyncMock(return_value=artifact),
        verify_conversation_access=AsyncMock(return_value=True),
        verify_artifact_mutation_access=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(module, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", AsyncMock(return_value=db))
    commit = AsyncMock(return_value=(artifact, {}, False, [], None))
    monkeypatch.setattr(
        module.ArtifactService, "update_artifact_state_and_record_action_events_if_matches_with_events", commit
    )
    capture = {"file_id": "rendered", "source_hash": html_chart_source_hash(html), "renderer_version": 5}
    with pytest.raises(ArtifactContentConflict, match="changed while its charts"):
        await module.ArtifactService.update_artifact_state_for_user_with_action_events(
            "art_1", {"html_chart_export": capture}, "user_1"
        )
    assert commit.await_args.kwargs["expected_content"] == {"html": html}
    capture["source_hash"] = html_chart_source_hash(source([100, 200]))
    commit.reset_mock()
    with pytest.raises(ArtifactContentConflict, match="changed while its charts"):
        await module.ArtifactService.update_artifact_state_for_user_with_action_events(
            "art_1", {"html_chart_export": capture}, "user_1"
        )
    commit.assert_not_awaited()


@pytest.mark.parametrize("extra", [{"categories": ["A"]}, {"options": {}}, {"colour": "blue"}])
def test_structured_native_charts_reject_unrenderable_extra_fields(extra):
    spec = {"type": "bar", "rows": [{"label": "A", "y": 1}], "series": [{"key": "y", "label": "Y"}], **extra}
    with pytest.raises(HtmlValidationError, match="Unsupported|without Apex options"):
        validate_html_canvas_document(f"<figure data-chart='{json.dumps(spec)}'></figure>")


def test_category_chart_rejects_json_integers_outside_browser_numeric_range():
    with pytest.raises(HtmlValidationError, match="finite"):
        validate_html_canvas_document(source([10**400, 1]))


@pytest.mark.parametrize("chart_type", [["bar"], {"type": "bar"}])
def test_category_chart_rejects_non_string_types_as_validation_errors(chart_type):
    spec = {"type": chart_type, "categories": ["A"], "series": [{"name": "Y", "data": [1]}]}
    with pytest.raises(HtmlValidationError, match="require categories"):
        validate_html_canvas_document(f"<figure data-chart='{json.dumps(spec)}'></figure>")
