"""A rejected HTML canvas emits nothing and records the violation for its owning agent."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.html_safety import HTML_SANDBOX_CONTRACT
from framework.services.artifact_service import ArtifactService, _normalize_content_for_persistence
from framework.streaming.artifact_middleware import ArtifactMiddleware

pytestmark = [pytest.mark.component, pytest.mark.mock_only, pytest.mark.streaming]

_SVG = (
    "<!DOCTYPE html><html><head><title>Locations</title></head><body>"
    '<svg viewBox="0 0 100 100"><rect width="30" height="95" fill="purple" /></svg>'
    "</body></html>"
)


@pytest.fixture
def store(monkeypatch):
    rows = {}

    async def create(*, artifact_type, content, **kwargs):
        validated = _normalize_content_for_persistence(artifact_type, content, previous=None)
        row = SimpleNamespace(id="art_canvas", artifact_type=artifact_type, content=validated, **kwargs)
        rows[row.id] = row
        return row

    async def update(*, artifact_id, content, state, **kwargs):
        row = rows[artifact_id]
        validated = _normalize_content_for_persistence(row.artifact_type, content, previous=row.content)
        row.content = validated
        row.state.update(state)
        return row

    monkeypatch.setattr(ArtifactService, "create_artifact_with_context", create)
    monkeypatch.setattr(ArtifactService, "update_artifact_content_state_with_context", update)
    monkeypatch.setattr(ArtifactService, "get_artifact", AsyncMock(side_effect=rows.get))

    # This root-only store has no delegated revisions; writes resolve to its saved row.
    async def get_artifact_for_write(artifact_id):
        return await ArtifactService.get_artifact(artifact_id)

    monkeypatch.setattr(ArtifactService, "get_artifact_for_write", get_artifact_for_write)
    return rows


async def emit(content, *, chunk_size, artifact_id=None):
    middleware = ArtifactMiddleware("conv_canvas", "msg_canvas", allowed_artifact_types={"html_canvas"})
    attr = f' id="{artifact_id}"' if artifact_id else ""
    text = f"<html_canvas{attr}>{json.dumps(content)}</html_canvas>Here is your rendered chart."
    output = ""
    for start in range(0, len(text), chunk_size):
        output += await middleware.process_chunk(text[start : start + chunk_size])
    output += await middleware.flush()
    return output, middleware


@pytest.mark.parametrize("chunk_size", [17, 10000])
@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ({"title": "Locations", "html": '<script>const api_key="private-chart-key"</script>'}, "Unsupported HTML tag"),
        ({"title": "Locations", "source_summary": "api_key=private-chart-key"}, "Field required"),
        ({"html": f'<div onghp_{"x" * 40}="private-chart-key">Chart</div>'}, "Inline event handlers"),
    ],
)
async def test_rejected_canvas_records_only_the_violation_and_emits_nothing(
    store, monkeypatch, chunk_size, content, reason
):
    warning = Mock()
    monkeypatch.setattr("framework.streaming.artifact_middleware.logger.warning", warning)

    output, middleware = await emit(content, chunk_size=chunk_size)

    assert output == ""
    assert middleware.generation_feedback is not None
    assert f"html: {reason}" in middleware.generation_feedback
    assert "Artifact content is invalid. Fields to correct:\nhtml: " in middleware.generation_feedback
    assert HTML_SANDBOX_CONTRACT not in middleware.generation_feedback
    assert get_artifact_default("html_canvas").body not in middleware.generation_feedback
    assert "Here is your rendered chart" not in output
    assert "artifact-marker" not in output
    assert "private-chart-key" not in output
    assert "ghp_" not in output
    assert "<script>" not in output
    assert store == {}
    assert await middleware.process_chunk("The chart is ready!") == ""
    assert await middleware.flush() == ""
    diagnostic = warning.call_args.kwargs["data"]
    assert diagnostic["conversation_id"] == "conv_canvas"
    assert diagnostic["message_id"] == "msg_canvas"
    assert "private-chart-key" not in str(diagnostic)
    assert "ghp_" not in str(diagnostic)
    assert "input" not in diagnostic
    assert diagnostic["artifact_type"] == "html_canvas"
    assert f"html: {reason}" in diagnostic["reason"]
    assert len(diagnostic["reason"]) <= 4096
    if reason == "Inline event handlers":
        assert diagnostic["reason"] == "html: Inline event handlers are not supported."


async def test_valid_svg_persists_and_rejected_revision_preserves_it(store):
    output, _ = await emit({"title": "Locations", "html": _SVG}, chunk_size=17)
    assert 'id="art_canvas"' in output
    assert 'has_renderable_payload="true"' in output
    assert output.endswith("Here is your rendered chart.")
    assert store["art_canvas"].content["html"] == _SVG

    output, middleware = await emit(
        {"title": "Broken", "html": "<script></script>"}, chunk_size=17, artifact_id="art_canvas"
    )
    assert output == ""
    assert "html: Unsupported HTML tag" in middleware.generation_feedback
    assert "artifact-marker" not in output
    assert store["art_canvas"].content["title"] == "Locations"
    assert store["art_canvas"].content["html"] == _SVG
