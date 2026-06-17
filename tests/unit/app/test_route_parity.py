"""Route-parity guard for the agent-execution endpoint split.

``app/endpoints/execution.py`` was split into focused modules
(``chat_preparation``, ``detached_stream``, ``direct_runs``,
``conversation_compression``, ``internal_evals``). The split's only safety
guarantee is route parity: every agent-execution route must keep its exact
``(method, path, name, operation_id)`` identity, and the mounted ASGI app must
expose the same total route surface as before the split.

These tests freeze both:

- the full set of ``agent-execution``-tagged routes (the split's blast radius),
  so a future edit that drops, renames, or re-paths any of them fails loudly,
  and
- the total mounted route count, so an edit that adds or removes a route
  anywhere in the app is also caught.

The expected sets below mirror the parity evidence on PR #349 (335 total
routes; the agent-execution routes spread across the split modules).
"""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

# Every route carrying the ``agent-execution`` tag, as ``(method, path, name,
# operation_id)``. These are the routes that the execution.py split moved across
# modules; this is the frozen contract the split must preserve.
EXPECTED_AGENT_EXECUTION_ROUTES: frozenset[tuple[str, str, str, str | None]] = frozenset(
    {
        ("GET", "/internal/evals/agents", "list_eval_agents_internal", None),
        ("POST", "/api/v1/agent/context/preload", "preload_context", "preload_current_user_context"),
        ("POST", "/api/v1/agent/{id}/chat", "chat_with_agent", None),
        (
            "POST",
            "/api/v1/agent/{id}/conversations/{conversation_id}/compress",
            "compress_conversation_history",
            None,
        ),
        ("POST", "/api/v1/agent/{id}/subagents/{subagent_id}/run", "run_sub_agent", None),
        ("POST", "/api/v1/agent/{id}/tools/{tool_id}/run", "run_tool", None),
        ("POST", "/internal/evals/{id}/chat", "chat_with_agent_internal", None),
    }
)

# Total number of distinct ``(method, path, name, operation_id)`` routes mounted
# on the ASGI app. The pure mechanical split preserved this exactly (335 routes,
# per PR #349's byte-identical parity diff against clean es/main). PR #368 added
# the ``/api/v1/integrations`` router (5 routes: GET "", GET/PUT/DELETE
# "/{integration_id}", POST "/{integration_id}/test"), raising the surface to 340.
# PR #379 added ``PUT /api/v1/agent/tools/catalog/{tool_identifier}/approval``,
# raising the surface to 341.
# PR #383 removed the dead ``/s3/*`` management router (7 routes: GET "/s3/status",
# GET "/s3/files", GET "/s3/stats", POST "/s3/upload", DELETE "/s3/file/{file_key}",
# GET "/s3/download/{file_key}", POST "/s3/cleanup-temp"), lowering the surface to 334.
# PR #410 added POST /api/v1/recommendations/generate (on-demand recommendation
# generation for the Core API), raising the surface to 335.
# When you intentionally add or remove routes, bump this count to match.
EXPECTED_TOTAL_ROUTE_COUNT = 335

# Pseudo-methods that FastAPI/Starlette synthesize for every route and that are
# not part of the declared API surface.
_NON_API_METHODS = frozenset({"HEAD", "OPTIONS"})


def _route_tuples() -> set[tuple[str, str, str, str | None]]:
    """Collect ``(method, path, name, operation_id)`` for every mounted route."""
    from app.asgi import app

    tuples: set[tuple[str, str, str, str | None]] = set()
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if not methods:
            continue
        for method in methods:
            if method in _NON_API_METHODS:
                continue
            tuples.add(
                (
                    method,
                    route.path,
                    route.name,
                    getattr(route, "operation_id", None),
                )
            )
    return tuples


@pytest.fixture(scope="module")
def route_tuples() -> set[tuple[str, str, str, str | None]]:
    return _route_tuples()


def _agent_execution_route_tuples() -> set[tuple[str, str, str, str | None]]:
    """Collect route tuples for routes carrying the ``agent-execution`` tag."""
    from app.asgi import app

    tuples: set[tuple[str, str, str, str | None]] = set()
    for route in app.routes:
        tags = getattr(route, "tags", None) or []
        if "agent-execution" not in tags:
            continue
        methods = getattr(route, "methods", None)
        if not methods:
            continue
        for method in methods:
            if method in _NON_API_METHODS:
                continue
            tuples.add(
                (
                    method,
                    route.path,
                    route.name,
                    getattr(route, "operation_id", None),
                )
            )
    return tuples


def test_agent_execution_routes_match_frozen_set():
    """The agent-execution route surface must equal the frozen contract exactly.

    Fails loudly if the split (or any later edit) drops, renames, or re-paths one
    of these routes, or registers a new one under the ``agent-execution`` tag.
    """
    actual = _agent_execution_route_tuples()

    missing = EXPECTED_AGENT_EXECUTION_ROUTES - actual
    extra = actual - EXPECTED_AGENT_EXECUTION_ROUTES

    assert not missing, f"agent-execution routes missing after split: {sorted(missing)}"
    assert not extra, f"unexpected agent-execution routes after split: {sorted(extra)}"
    assert actual == EXPECTED_AGENT_EXECUTION_ROUTES


def test_total_mounted_route_count_unchanged(route_tuples):
    """The mechanical split must not change the total mounted route surface."""
    assert len(route_tuples) == EXPECTED_TOTAL_ROUTE_COUNT, (
        f"expected {EXPECTED_TOTAL_ROUTE_COUNT} routes, found {len(route_tuples)}; "
        "the endpoint split must preserve the full route surface"
    )
