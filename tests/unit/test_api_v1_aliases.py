"""Tests that pin the ``/api/v1/*`` URL surface invariants.

Three concerns:

- **Customer-facing routes under /api/v1**: every customer-facing router
  is reachable under ``/api/v1/...``. That's the one true URL shape.
- **No legacy mounts**: the legacy URL prefixes that PR #318 temporarily
  dual-mounted (``/agent/*``, ``/artifacts/*``, ``/api/<name>/*``,
  bareword ``/memory``, ``/tasks``, etc.) must NOT resolve — those mounts
  were deleted in W2.9.
- **Internal isolation**: ``/internal/*`` routers are not under
  ``/api/v1`` — they're machine-to-machine and stay pinned.
- **System probes unversioned**: ``/``, ``/health``, ``/ready`` stay at
  the root — ALB/k8s hit fixed paths.
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def asgi_routes() -> set[str]:
    """Collect every registered route path once per module."""
    from app.asgi import app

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
            "/api/v1/agent/{id}/chat",
        ],
    )
    def test_v1_route_registered(self, asgi_routes: set[str], v1_path: str):
        assert v1_path in asgi_routes, f"v1 route {v1_path!r} missing — customer integration would 404"


class TestLegacyMountsDeleted:
    """Legacy URL prefixes that W1.10 dual-mounted must not respond."""

    @pytest.mark.parametrize(
        "legacy_prefix",
        [
            # Non-``/api`` router prefixes
            "/agent",
            "/agents",
            "/models",
            "/artifacts",
            "/attachments",
            "/cancel",
            "/memory",
            "/settings",
            "/tasks",
            "/skills",
            "/artifact-types",
            "/knowledge",
            "/knowledge-bases",
            # ``/api/<name>`` (unversioned) router prefixes
            "/api/activity",
            "/api/approvals",
            "/api/attachments",
            "/api/batches",
            "/api/completions",
            "/api/conversations",
            "/api/emails",
            "/api/files",
            "/api/llm",
            "/api/meetings",
            "/api/questions",
            "/api/knowledge-bases",
        ],
    )
    def test_legacy_prefix_has_no_routes(self, asgi_routes: set[str], legacy_prefix: str):
        """No route may start with a legacy prefix anymore."""
        bleed = [path for path in asgi_routes if path == legacy_prefix or path.startswith(f"{legacy_prefix}/")]
        assert not bleed, f"Legacy prefix {legacy_prefix!r} still has routes: {bleed[:5]}"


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


class TestRetiredVapiSurface:
    """The retired provider vertical must not leave callable routes behind."""

    @pytest.mark.parametrize("retired_prefix", ["/api/vapi", "/api/calls", "/api/v1/calls"])
    def test_retired_call_prefix_has_no_routes(self, asgi_routes: set[str], retired_prefix: str):
        bleed = [path for path in asgi_routes if path == retired_prefix or path.startswith(f"{retired_prefix}/")]
        assert not bleed, f"Retired call prefix {retired_prefix!r} still has routes: {bleed}"

    def test_retired_tool_is_absent_from_runtime_discovery_and_main_defaults(self):
        from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
        from config.settings import MAIN_AGENT_NAME
        from framework.registry import tool_registry
        from framework.tools.discovery import import_tool_modules

        import_tool_modules()

        assert tool_registry.get_tool("make_call") is None
        assert "make_call" not in SYSTEM_AGENT_TOOL_DEFAULTS[MAIN_AGENT_NAME]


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


class TestLegacyRequestReturns404:
    """Integration-level smoke: a representative legacy URL 404s through FastAPI.

    This pins the "legacy is gone" invariant at the request layer, not just the
    route-registration layer — if a future middleware accidentally rewrote
    legacy paths back onto handlers, the route-registration tests above would
    still pass but this would fail. Uses ``ASGITransport`` directly (skipping
    ``TestClient``'s lifespan context) so these tests don't fight with
    event-loop-scoped singletons initialised in the app lifespan.
    """

    @pytest.mark.asyncio
    async def test_legacy_agent_chat_returns_404(self):
        from httpx import ASGITransport, AsyncClient

        from app.asgi import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/agent/any-id/chat", json={"message": "hi"})
        assert resp.status_code == 404, f"Legacy path /agent/<id>/chat should 404 after W2.9, got {resp.status_code}"

    @pytest.mark.asyncio
    async def test_legacy_artifacts_returns_404(self):
        from httpx import ASGITransport, AsyncClient

        from app.asgi import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/artifacts/any-id")
        assert resp.status_code == 404, f"Legacy path /artifacts/<id> should 404 after W2.9, got {resp.status_code}"

    @pytest.mark.asyncio
    async def test_legacy_api_approvals_returns_404(self):
        from httpx import ASGITransport, AsyncClient

        from app.asgi import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/approvals/pending")
        assert resp.status_code == 404, (
            f"Legacy path /api/approvals/pending should 404 after W2.9, got {resp.status_code}"
        )
