"""Canonical public routes, fixed internal routes, and system probe registration."""

from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def asgi_routes() -> set[str]:
    """Collect every registered route path once per module."""
    from agentflow_core.app.asgi import app

    return {route.path for route in app.routes if hasattr(route, "path")}


class TestV1RoutesMounted:
    """Every customer-facing endpoint resolves under ``/api/v1``."""

    @pytest.mark.parametrize(
        "v1_path",
        [
            "/api/v1/approvals/pending",
            "/api/v1/attachments",
            "/api/v1/batches",
            "/api/v1/conversations/{conversation_id}",
            "/api/v1/llm/chat",
            "/api/v1/questions/{question_id}/respond",
            "/api/v1/artifacts/{artifact_id}",
            "/api/v1/cancel/{call_id}",
            "/api/v1/memories",
            "/api/v1/settings",
            "/api/v1/knowledge-bases",
            "/api/v1/documents/viewer",
            "/api/v1/agents/{agent_id}/chat",
        ],
    )
    def test_v1_route_registered(self, asgi_routes: set[str], v1_path: str):
        assert v1_path in asgi_routes, f"v1 route {v1_path!r} missing — customer integration would 404"


def test_every_route_uses_a_canonical_public_internal_or_system_path(asgi_routes: set[str]):
    system_paths = {"/", "/health", "/ready", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    unversioned_public_paths = sorted(
        path for path in asgi_routes if path not in system_paths and not path.startswith(("/api/v1/", "/internal/"))
    )

    assert unversioned_public_paths == [], f"Public routes must use /api/v1/: {unversioned_public_paths}"


class TestInternalPathsNotUnderV1:
    """Machine-to-machine ``/internal/*`` routers must not leak into /api/v1."""

    @pytest.mark.parametrize(
        "internal_path_fragment",
        ["/internal/evals", "/internal/llm"],
    )
    def test_internal_not_under_v1(self, asgi_routes: set[str], internal_path_fragment: str):
        for path in asgi_routes:
            assert not path.startswith(f"/api/v1{internal_path_fragment}"), (
                f"Internal path {path!r} leaked into the public /api/v1 surface"
            )

    @pytest.mark.parametrize(
        "internal_prefix",
        ["/internal/evals", "/internal/llm"],
    )
    def test_internal_still_at_fixed_path(self, asgi_routes: set[str], internal_prefix: str):
        """Internal routers kept their unversioned paths — machine clients stay pinned."""
        assert any(p == internal_prefix or p.startswith(f"{internal_prefix}/") for p in asgi_routes), (
            f"Internal prefix {internal_prefix!r} is missing from route table"
        )


class TestSystemProbesUnversioned:
    """Health/readiness probes stay unversioned — ALB/k8s hit fixed paths."""

    @pytest.mark.parametrize("probe", ["/", "/health", "/ready"])
    def test_probe_still_registered(self, asgi_routes: set[str], probe: str):
        assert probe in asgi_routes
