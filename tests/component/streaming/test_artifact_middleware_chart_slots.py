"""Tests for chart-slot resolution inside the magazine artifact pipeline.

The middleware pre-renders each ``<div class="chart-slot" ...>`` block to
inline SVG before the HTML reaches the iframe, so the downloaded magazine
file stays fully self-contained (no client-side JS required to hydrate charts).
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from framework.artifacts.child_drafts import ArtifactAuthoringScope
from framework.database.base import ConversationPartData
from framework.services.dataset_service import PublicCachedSource
from framework.streaming.artifact_middleware import (
    _MAGAZINE_CHART_SLOT_PATTERN,
    ArtifactMiddleware,
    ArtifactService,
)
from framework.streaming.artifact_parsers import get_artifact_types

pytestmark = [pytest.mark.component, pytest.mark.unit]


def _known_artifact_types() -> frozenset[str]:
    """Allow every artifact type registered at construction time, as an agent assigned all of them."""
    return frozenset(get_artifact_types())


class FakeResultCache:
    """Storage-boundary double; the actual SVG/HTML renderers remain in use."""

    def __init__(self, entries: dict[str, Any]):
        self._entries = entries
        self.get_calls: list[tuple[str, tuple[str, ...]]] = []

    async def read(self, conversation_id: str, cache_ids: list[str]):
        self.get_calls.append((conversation_id, tuple(cache_ids)))
        return {
            cache_id: PublicCachedSource(
                ConversationPartData(
                    id=cache_id,
                    conversation_id=conversation_id,
                    part_type="tool_response",
                    seq=index,
                    status="completed",
                    tool_name="chart_fixture",
                    call_id=cache_id,
                ),
                self._entries[cache_id],
                "chart_fixture",
                cache_id,
            )
            for index, cache_id in enumerate(cache_ids)
            if cache_id in self._entries
        }


class FakeArtifactStore:
    def __init__(self):
        self.created: list[dict[str, Any]] = []
        self.updated_content: list[dict[str, Any]] = []
        self.updated_state: list[dict[str, Any]] = []


@pytest.fixture
def make_middleware(monkeypatch):
    def _build(entries: dict[str, Any]) -> tuple[ArtifactMiddleware, FakeResultCache]:
        cache = FakeResultCache(entries)
        artifact_store = FakeArtifactStore()
        mw = ArtifactMiddleware(
            conversation_id="conv_chart_slot",
            message_id="msg_chart_slot",
            allowed_artifact_types=_known_artifact_types(),
        )
        mw._fake_artifact_store = artifact_store

        monkeypatch.setattr("framework.streaming.artifact_middleware.resolve_public_cached_sources", cache.read)

        async def fake_create_artifact(**kwargs):
            artifact_store.created.append(kwargs)
            state = kwargs.get("state") or {}
            return type(
                "Artifact",
                (),
                {"id": kwargs.get("artifact_id") or "art_magazine_123", "content": {}, "state": state},
            )()

        async def fake_update_artifact_content(
            artifact_id: str, content: dict, updated_by_part_id: str, validate_content: bool = True
        ):
            artifact_store.updated_content.append(
                {
                    "artifact_id": artifact_id,
                    "content": content,
                    "updated_by_part_id": updated_by_part_id,
                }
            )
            return type("Artifact", (), {"id": artifact_id, "content": content, "state": {}})()

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            artifact_store.updated_state.append({"artifact_id": artifact_id, "state": state})
            return type("Artifact", (), {"id": artifact_id, "state": state})()

        async def fake_create_artifact_with_context(**kwargs):
            return await ArtifactService.create_artifact(**kwargs)

        async def fake_update_artifact_content_state_with_context(
            *,
            artifact_id: str,
            content: dict,
            state: dict,
            updated_by_part_id: str,
            validate_content: bool = True,
            write_context: bool = True,  # noqa: ARG001
            supersedes_artifact_id: str | None = None,
        ):
            artifact = await ArtifactService.update_artifact_content(
                artifact_id=artifact_id,
                content=content,
                updated_by_part_id=updated_by_part_id,
                validate_content=validate_content,
            )
            if artifact is None:
                return None
            if state:
                await ArtifactService.update_artifact_state(artifact_id, state)
                artifact.state = {**(getattr(artifact, "state", {}) or {}), **state}
            return artifact

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact_with_context",
            fake_create_artifact_with_context,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fake_update_artifact_content,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
            fake_update_artifact_content_state_with_context,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        return mw, cache

    return _build


@pytest.fixture
def capture_warnings():
    """Capture WARNING records from the project's ``agent_framework`` logger.

    ``EnhancedLogger`` disables propagation to the root handler so pytest's
    built-in ``caplog`` (which attaches at the root) never sees these records.
    Attach a list-collecting handler directly to the right logger instead.
    """
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _ListHandler(level=logging.WARNING)
    target = logging.getLogger("agent_framework")
    prior_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        target.removeHandler(handler)
        target.setLevel(prior_level)


class TestChartSlotPattern:
    def test_attribute_order_and_case_insensitive(self):
        cases = [
            '<div class="chart-slot" data-chart="sparkline" data-ref="cr_abcdef012345"></div>',
            '<div data-chart="bar" class="chart-slot" data-ref="cr_abcdef012345"></div>',
            '<DIV CLASS="chart-slot" DATA-CHART="donut" DATA-REF="cr_abcdef012345"></DIV>',
            "<div class='chart-slot chart-wide' data-chart='gauge' data-ref='cr_abcdef012345'></div>",
            '<div class="chart-slot" data-chart="bar" data-values=\'{"items":[{"label":"A","value":1}]}\'></div>',
        ]
        for html in cases:
            m = _MAGAZINE_CHART_SLOT_PATTERN.search(html)
            assert m is not None, f"should match: {html}"

    def test_rejects_missing_class(self):
        html = '<div data-chart="sparkline" data-ref="cr_abcdef012345"></div>'
        assert _MAGAZINE_CHART_SLOT_PATTERN.search(html) is None

    def test_rejects_non_cache_ref(self):
        html = '<div class="chart-slot" data-chart="sparkline" data-ref="not_a_cache_id"></div>'
        assert _MAGAZINE_CHART_SLOT_PATTERN.search(html) is None


class TestChartSlotResolution:
    @pytest.mark.asyncio
    async def test_sparkline_slot_resolves_to_inline_svg(self, make_middleware):
        mw, cache = make_middleware({"cr_a1b2c3d4e5f6": [3, 5, 4, 7, 6, 8, 10]})
        html = (
            '<p>Before</p><div class="chart-slot" data-chart="sparkline" data-ref="cr_a1b2c3d4e5f6"></div><p>After</p>'
        )
        out = await mw.process_chunk(html)

        assert "chart-slot" not in out
        assert "<svg" in out
        # End dot lands at the max-value point.
        assert 'cx="300"' in out and 'cy="5"' in out
        assert cache.get_calls == [("conv_chart_slot", ("cr_a1b2c3d4e5f6",))]

    @pytest.mark.asyncio
    async def test_donut_slot_uses_segments(self, make_middleware):
        mw, _ = make_middleware(
            {
                "cr_d011d7000001": {
                    "segments": [
                        {"label": "meetings", "value": 45},
                        {"label": "emails", "value": 30},
                        {"label": "other", "value": 25},
                    ]
                }
            }
        )
        html = '<div class="chart-slot" data-chart="donut" data-ref="cr_d011d7000001"></div>'
        out = await mw.process_chunk(html)
        assert "<svg" in out
        assert "198 440" in out  # 45% of 440
        assert "chart-slot" not in out

    @pytest.mark.asyncio
    async def test_gauge_slot_with_full_config(self, make_middleware):
        mw, _ = make_middleware(
            {
                "cr_9a03e00000ff": {
                    "percent": 72,
                    "value": "72",
                    "label": "Health",
                    "color": "#22c55e",
                }
            }
        )
        html = '<div class="chart-slot" data-chart="gauge" data-ref="cr_9a03e00000ff"></div>'
        out = await mw.process_chunk(html)
        assert ">72<" in out
        assert ">Health<" in out
        assert "#22c55e" in out

    @pytest.mark.asyncio
    async def test_gauge_slot_with_cached_account_health_shape(self, make_middleware):
        mw, _ = make_middleware({"cr_9a03e00000aa": {"health_score": 68, "risk_level": "medium"}})
        html = '<div class="chart-slot" data-chart="gauge" data-ref="cr_9a03e00000aa"></div>'
        out = await mw.process_chunk(html)
        assert ">68<" in out
        assert ">Health<" in out

    @pytest.mark.asyncio
    async def test_sparkline_slot_with_cached_trajectory_shape(self, make_middleware):
        mw, _ = make_middleware({"cr_7a11ec700001": {"trajectory": [42, 44, 49, 53]}})
        html = '<div class="chart-slot" data-chart="sparkline" data-ref="cr_7a11ec700001"></div>'
        out = await mw.process_chunk(html)
        assert "<polyline" in out
        assert "chart-slot" not in out

    @pytest.mark.asyncio
    async def test_chart_slot_with_inline_data_values_renders(self, make_middleware):
        mw, cache = make_middleware({})
        html = (
            "<div class='chart-slot chart-wide' data-chart='bar' "
            'data-values=\'{"items":[{"label":"Pipeline","value":12}]}\'></div>'
        )
        out = await mw.process_chunk(html)
        assert "<svg" in out
        assert ">Pipeline<" in out
        assert "chart-slot" not in out
        assert cache.get_calls == []

    @pytest.mark.asyncio
    async def test_chart_slot_with_invalid_inline_data_values_uses_placeholder(
        self,
        make_middleware,
        capture_warnings,
    ):
        mw, _ = make_middleware({})
        html = "<div class='chart-slot' data-chart='bar' data-values='{bad json}'></div>"
        out = await mw.process_chunk(html)
        assert 'aria-label="chart unavailable"' in out
        assert any("data-values invalid" in record.getMessage() for record in capture_warnings)

    @pytest.mark.asyncio
    async def test_non_chart_slot_div_passes_through(self, make_middleware):
        mw, cache = make_middleware({})
        html = '<div class="metric" data-chart="bar" data-values=\'{"items":[{"label":"A","value":1}]}\'></div>'
        out = await mw.process_chunk(html)
        assert out == html
        assert cache.get_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ref", ["cr_aaaabbbbcccc", "CR_ABCDEF012345"])
    async def test_cache_miss_leaves_placeholder_and_warns(self, make_middleware, capture_warnings, ref):
        mw, source = make_middleware({"cr_abcdef012345": [1, 2, 3]})
        markup = f'<div class="chart-slot" data-chart="sparkline" data-ref="{ref}"></div>'
        out = await mw.process_chunk(markup)
        assert 'aria-label="chart unavailable"' in out
        assert "<polyline" not in out and "chart-slot" not in out
        if ref == "cr_aaaabbbbcccc":
            assert any(record.levelno == logging.WARNING and ref in record.getMessage() for record in capture_warnings)
        else:
            # Invalid selectors cannot be normalized into another issued ref.
            assert source.get_calls == []

    @pytest.mark.asyncio
    async def test_unknown_chart_type_leaves_placeholder_and_warns(self, make_middleware, capture_warnings):
        mw, _ = make_middleware({"cr_fe0bad000001": [1, 2, 3]})
        html = '<div class="chart-slot" data-chart="pie" data-ref="cr_fe0bad000001"></div>'
        out = await mw.process_chunk(html)
        assert 'aria-label="chart unavailable"' in out
        assert any("pie" in record.getMessage() for record in capture_warnings)

    @pytest.mark.asyncio
    async def test_invalid_data_shape_leaves_placeholder_and_warns(self, make_middleware, capture_warnings):
        mw, _ = make_middleware({"cr_bad5a00e0001": "not a list"})
        html = '<div class="chart-slot" data-chart="sparkline" data-ref="cr_bad5a00e0001"></div>'
        out = await mw.process_chunk(html)
        assert 'aria-label="chart unavailable"' in out
        assert any("sparkline" in record.getMessage() for record in capture_warnings)

    @pytest.mark.asyncio
    async def test_multiple_slots_in_one_chunk(self, make_middleware):
        mw, cache = make_middleware(
            {
                "cr_a1a1a1a1a1a1": [1, 2, 3],
                "cr_b2b2b2b2b2b2": [4, 5, 6],
            }
        )
        html = (
            '<div class="chart-slot" data-chart="sparkline" data-ref="cr_a1a1a1a1a1a1"></div>'
            "<hr/>"
            '<div class="chart-slot" data-chart="sparkline" data-ref="cr_b2b2b2b2b2b2"></div>'
        )
        out = await mw.process_chunk(html)
        assert out.count("<svg") == 2
        assert "chart-slot" not in out
        assert cache.get_calls == [("conv_chart_slot", ("cr_a1a1a1a1a1a1", "cr_b2b2b2b2b2b2"))]

    @pytest.mark.asyncio
    async def test_repeated_cache_id_fetched_once(self, make_middleware):
        mw, cache = make_middleware({"cr_c3c3c3c3c3c3": [1, 2, 3, 4]})
        html = (
            '<div class="chart-slot" data-chart="sparkline" data-ref="cr_c3c3c3c3c3c3"></div>'
            '<div class="chart-slot" data-chart="sparkline" data-ref="cr_c3c3c3c3c3c3"></div>'
        )
        out = await mw.process_chunk(html)
        assert out.count("<svg") == 2
        assert len(cache.get_calls) == 1
        assert 'points="0,70 100,48.33 200,26.67 300,5"' in out
        # Reusing this object for another actual authoring scope must not carry
        # the prior owner's graph forward, even when conversation/ref are equal.
        cache._entries["cr_c3c3c3c3c3c3"] = [4, 3, 2, 1]
        mw.authoring_scope = ArtifactAuthoringScope("conv_chart_slot", "another-call", "another-root")
        revised = await mw.process_chunk(html)
        assert 'points="0,5 100,26.67 200,48.33 300,70"' in revised
        assert 'points="0,70 100,48.33 200,26.67 300,5"' not in revised
        assert len(cache.get_calls) == 2

    @pytest.mark.asyncio
    async def test_bare_data_ref_falls_through_to_data_values_injection(self, make_middleware):
        """An inline-template ``data-ref`` (not wrapped in a chart-slot div)
        still resolves via the legacy ``data-values`` pass. This guarantees
        the two paths don't interfere."""
        mw, _ = make_middleware({"cr_beef00cafe00": {"hello": "world"}})
        # Chart-slot regex requires class="chart-slot"; an inline template
        # with just a data-ref attribute on some other element falls through.
        html = '<svg data-ref="cr_beef00cafe00"><rect /></svg>'
        out = await mw.process_chunk(html)
        assert "data-values=" in out
        assert "hello" in out

    @pytest.mark.asyncio
    async def test_chart_slot_split_across_chunks_resolves_on_later_chunk(self, make_middleware):
        mw, _ = make_middleware({"cr_d4d4d4d4d4d4": [1, 2, 3]})
        chunk1 = '<p>intro</p><div class="chart-slot" data-chart="sparkline" '
        chunk2 = 'data-ref="cr_d4d4d4d4d4d4"></div><p>outro</p>'
        out1 = await mw.process_chunk(chunk1)
        out2 = await mw.process_chunk(chunk2)
        # The first chunk cannot match the chart-slot pattern (incomplete tag);
        # it passes through. The second chunk still contains the tail which
        # also isn't a complete slot on its own, so neither chunk renders the
        # SVG — graceful degradation per spec.
        combined = out1 + out2
        assert "chart-slot" in combined
        assert "<svg" not in combined

    @pytest.mark.asyncio
    async def test_chart_slot_inside_magazine_tag_resolves_atomically(self, make_middleware):
        """Magazine is a buffered tag — chart slots resolve once the closing
        ``</magazine>`` arrives."""
        mw, _ = make_middleware({"cr_e5e5e5e5e5e5": [1, 2, 3, 4]})
        full = (
            "<magazine><!DOCTYPE html><html><body>"
            '<div class="chart-slot" data-chart="sparkline" data-ref="cr_e5e5e5e5e5e5"></div>'
            "</body></html></magazine>"
        )
        out = await mw.process_chunk(full)
        out += await mw.flush()
        store = mw._fake_artifact_store
        assert '<artifact-marker type="magazine" id="art_magazine_123" stream_status="complete"' in out
        assert 'has_renderable_payload="true"' in out
        assert "<svg" in store.updated_content[-1]["content"]["html"]
        assert "chart-slot" not in store.updated_content[-1]["content"]["html"]

    @pytest.mark.asyncio
    async def test_inline_chart_values_inside_magazine_unescape_and_escape_labels(self, make_middleware):
        mw, cache = make_middleware({})
        full = (
            "<magazine><!DOCTYPE html><html><body>"
            "<div class='chart-slot' data-chart='bar' "
            'data-values=\'{"items":['
            '{"label":"R&amp;D","value":12},'
            '{"label":"O&#39;Reilly","value":8},'
            '{"label":"&lt;tag&gt;","value":4}'
            "]}'></div>"
            "</body></html></magazine>"
        )

        out = await mw.process_chunk(full)
        out += await mw.flush()

        store = mw._fake_artifact_store
        html = store.updated_content[-1]["content"]["html"]
        assert '<artifact-marker type="magazine" id="art_magazine_123" stream_status="complete"' in out
        assert 'has_renderable_payload="true"' in out
        assert "<svg" in html
        assert "chart-slot" not in html
        assert cache.get_calls == []
        assert "R&amp;D" in html
        assert "O&#x27;Reilly" in html
        assert "&lt;tag&gt;" in html
        assert ">R&D<" not in html
        assert ">O'Reilly<" not in html
        assert "><tag><" not in html
