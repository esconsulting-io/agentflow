"""Tests for the ``/api/v1/*`` URL alias phase.

Two concerns:

- **Backward compat**: every legacy customer-facing path (``/api/meetings``,
  ``/artifacts``, ``/agent/<id>/chat``, etc.) must still resolve to a
  registered route. The Syncly SPA and any third-party caller on the old
  URLs keeps working.
- **New surface**: the canonical ``/api/v1/...`` mounts must exist for
  every customer-facing router. Customers integrate against these.
- **Internal isolation**: ``/internal/*`` routers are *not* aliased
  under ``/api/v1`` — they're machine-to-machine and must stay pinned.

The SDK's ``_normalize_path`` helper is covered separately in
``tests/unit/test_sdk_v1_normalization.py`` since it has no dependency on
the FastAPI app.
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def asgi_routes() -> set[str]:
    """Collect every registered route path once per module."""
    from app.asgi import app

    return {route.path for route in app.routes if hasattr(route, "path")}


class TestLegacyPathsPreserved:
    @pytest.mark.parametrize(
        "legacy_path",
        [
            # Previously-``/api/<name>`` routers — still reachable via
            # their pre-PR paths after the dual-mount.
            "/api/activity/timeline",
            "/api/approvals/pending",
            "/api/attachments",
            "/api/batches",
            "/api/conversations/{conversation_id}",
            "/api/emails/send",
            "/api/llm/cache/stats",
            "/api/meetings/summarize-transcript",
            "/api/questions/{question_id}/respond",
            "/api/s3/stats",
            # Non-``/api`` routers that the SPA still calls.
            "/artifacts/{artifact_id}",
            "/cancel/{call_id}",
            "/memory/blocks",
            "/settings",
            "/tasks/",
            "/knowledge-bases",
            "/agent/{id}/chat",
        ],
    )
    def test_legacy_path_registered(self, asgi_routes: set[str], legacy_path: str):
        assert legacy_path in asgi_routes, f"Legacy path {legacy_path!r} disappeared — backward compat broken"


class TestV1AliasesMounted:
    @pytest.mark.parametrize(
        "v1_path",
        [
            "/api/v1/activity/timeline",
            "/api/v1/approvals/pending",
            "/api/v1/attachments",
            "/api/v1/batches",
            "/api/v1/conversations/{conversation_id}",
            "/api/v1/emails/send",
            "/api/v1/llm/cache/stats",
            "/api/v1/meetings/summarize-transcript",
            "/api/v1/questions/{question_id}/respond",
            "/api/v1/s3/stats",
            "/api/v1/artifacts/{artifact_id}",
            "/api/v1/cancel/{call_id}",
            "/api/v1/memory/blocks",
            "/api/v1/settings",
            "/api/v1/tasks/",
            "/api/v1/knowledge-bases",
            "/api/v1/agent/{id}/chat",
            # doc_router lives under /knowledge, not /knowledge-bases —
            # covers the non-``/api`` v1 alias explicitly.
            "/api/v1/knowledge/document",
        ],
    )
    def test_v1_alias_registered(self, asgi_routes: set[str], v1_path: str):
        assert v1_path in asgi_routes, f"v1 alias {v1_path!r} missing — customer integration would 404"


class TestInternalPathsNotAliased:
    """Machine-to-machine ``/internal/*`` routers must not leak into /api/v1."""

    @pytest.mark.parametrize(
        "internal_path_fragment",
        ["/internal/evals", "/internal/llm", "/internal/journey"],
    )
    def test_internal_not_under_v1(self, asgi_routes: set[str], internal_path_fragment: str):
        for path in asgi_routes:
            assert not path.startswith(f"/api/v1{internal_path_fragment}"), (
                f"Internal path {path!r} leaked into the public /api/v1 surface"
            )


class TestSystemProbesUnversioned:
    """Health/readiness probes stay unversioned — ALB/k8s hit fixed paths."""

    @pytest.mark.parametrize("probe", ["/", "/health", "/ready"])
    def test_probe_still_registered(self, asgi_routes: set[str], probe: str):
        assert probe in asgi_routes

    @pytest.mark.parametrize("probe", ["/health", "/ready"])
    def test_probe_not_aliased_under_v1(self, asgi_routes: set[str], probe: str):
        assert f"/api/v1{probe}" not in asgi_routes, (
            f"Health probe {probe!r} should NOT be versioned; k8s/ALB call unversioned paths"
        )


class TestMountCoverage:
    def test_every_legacy_api_path_has_v1_counterpart(self, asgi_routes: set[str]):
        """Any ``/api/X`` that existed pre-PR must have a ``/api/v1/X`` mirror.

        Webhook receivers (``/api/vapi/...``, ``/api/calls/...``) are
        intentionally excluded — Vapi calls fixed paths, and versioning
        them under ``/api/v1`` would either desync the webhook URL we
        registered upstream or create dead aliases nobody calls.
        """
        legacy = {p for p in asgi_routes if p.startswith("/api/") and not p.startswith("/api/v1/")}
        legacy -= {p for p in legacy if p.startswith("/api/vapi/") or p.startswith("/api/calls/")}
        missing = []
        for legacy_path in legacy:
            expected_v1 = "/api/v1/" + legacy_path[len("/api/") :]
            if expected_v1 not in asgi_routes:
                missing.append((legacy_path, expected_v1))
        assert not missing, f"Legacy paths without v1 aliases: {missing[:10]}"

    @pytest.mark.parametrize(
        "legacy_prefix",
        ["/artifacts", "/memory", "/settings", "/tasks", "/cancel", "/knowledge-bases", "/knowledge"],
    )
    def test_non_api_legacy_prefix_has_v1_counterpart(self, asgi_routes: set[str], legacy_prefix: str):
        """Routers mounted at non-``/api`` prefixes (SPA-accessed) must also
        have ``/api/v1/<prefix>/...`` aliases registered. Catches a regression
        where someone drops one of these routers from ``_V1_ALIAS_ROUTERS``.
        """
        legacy_for_prefix = {p for p in asgi_routes if p == legacy_prefix or p.startswith(f"{legacy_prefix}/")}
        assert legacy_for_prefix, f"Sanity: expected some legacy routes under {legacy_prefix!r}"
        missing = []
        for legacy_path in legacy_for_prefix:
            expected_v1 = f"/api/v1{legacy_path}"
            if expected_v1 not in asgi_routes:
                missing.append((legacy_path, expected_v1))
        assert not missing, f"Non-/api legacy paths without v1 aliases under {legacy_prefix!r}: {missing[:5]}"
