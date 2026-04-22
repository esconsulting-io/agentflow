"""Tests for ``agentflow._transport._normalize_path``.

The SDK transport rewrites every outgoing path onto the ``/api/v1`` surface
so callers (and in-repo SDK resources) can keep legacy path strings while
hitting the canonical customer-facing URLs. This test pins that contract
across the categories the helper needs to distinguish:

- already-v1 paths pass through unchanged
- unversioned system probes (``/``, ``/health``, ``/ready``) and
  machine-only ``/internal/*`` paths bypass the prefix
- legacy ``/api/<name>`` paths have the ``/api`` stripped and ``/api/v1``
  prepended
- everything else gets ``/api/v1`` prepended
- input without a leading slash is still normalised
"""

from __future__ import annotations

import pytest

from agentflow._transport import _normalize_path


class TestAlreadyVersioned:
    @pytest.mark.parametrize(
        "path",
        ["/api/v1", "/api/v1/", "/api/v1/skills", "/api/v1/agent/abc/chat"],
    )
    def test_passthrough(self, path: str):
        assert _normalize_path(path) == path


class TestUnversionedPassthrough:
    @pytest.mark.parametrize("path", ["/", "/health", "/ready"])
    def test_system_probes_pass_through(self, path: str):
        assert _normalize_path(path) == path

    @pytest.mark.parametrize(
        "path",
        ["/internal/evals/run", "/internal/llm/cache", "/internal/journey/chat"],
    )
    def test_internal_paths_pass_through(self, path: str):
        assert _normalize_path(path) == path


class TestLegacyApiMigration:
    @pytest.mark.parametrize(
        "legacy,expected",
        [
            ("/api/approvals/pending", "/api/v1/approvals/pending"),
            ("/api/meetings", "/api/v1/meetings"),
            ("/api/conversations/abc/timeline", "/api/v1/conversations/abc/timeline"),
            ("/api/knowledge-bases", "/api/v1/knowledge-bases"),
        ],
    )
    def test_legacy_api_gets_rewritten(self, legacy: str, expected: str):
        assert _normalize_path(legacy) == expected


class TestNonApiMigration:
    @pytest.mark.parametrize(
        "legacy,expected",
        [
            ("/skills", "/api/v1/skills"),
            ("/artifacts/abc", "/api/v1/artifacts/abc"),
            ("/memory/blocks", "/api/v1/memory/blocks"),
            ("/agent/xyz/chat", "/api/v1/agent/xyz/chat"),
            ("/tasks/123", "/api/v1/tasks/123"),
        ],
    )
    def test_non_api_gets_prefixed(self, legacy: str, expected: str):
        assert _normalize_path(legacy) == expected


class TestEdgeCases:
    def test_missing_leading_slash_is_added(self):
        assert _normalize_path("skills") == "/api/v1/skills"

    def test_repeated_normalisation_is_idempotent(self):
        first = _normalize_path("/skills")
        assert first == "/api/v1/skills"
        assert _normalize_path(first) == first


class TestTransportAppliesNormalisation:
    """Spot-check that every exit point on the transport runs paths through
    ``_normalize_path`` — the greenlight on #318 flagged ``post_multipart``
    as initially missing this call. This test guards the regression.
    """

    @pytest.mark.parametrize("method_name", ["request", "stream_sse", "post_multipart"])
    def test_transport_method_source_calls_normalize(self, method_name: str):
        import inspect

        from agentflow import _transport

        method = getattr(_transport.AsyncTransport, method_name)
        source = inspect.getsource(method)
        assert "_normalize_path(path)" in source, (
            f"AsyncTransport.{method_name} must call _normalize_path(path) so SDK calls "
            "land on the /api/v1 surface. Add ``path = _normalize_path(path)`` near the top."
        )
