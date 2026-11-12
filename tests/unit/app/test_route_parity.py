"""Route-parity guard for the agent-execution endpoint split.

``app/endpoints/execution.py`` was split into focused modules
(``chat_preparation``, ``detached_stream``, ``direct_runs``,
``conversation_compression``, ``internal_evals``). The split's only safety
guarantee is route parity: every agent-execution route must keep its exact
``(method, path, name, operation_id)`` identity.

The expected set below freezes the ``agent-execution``-tagged routes so a
future edit that drops, renames, or re-paths any of them fails loudly.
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
        ("GET", "/internal/evals/models", "list_eval_models_internal", None),
        ("GET", "/internal/evals/runs/{run_id}", "get_eval_conversation_run_context", None),
        ("POST", "/api/v1/agents/{agent_id}/chat", "chat_with_agent", None),
        ("POST", "/api/v1/agents/{agent_id}/prewarm", "prewarm_agent_cache", None),
        (
            "POST",
            "/api/v1/agents/{agent_id}/conversations/{conversation_id}/compress",
            "compress_conversation_history",
            None,
        ),
        ("POST", "/api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}/run", "run_sub_agent", None),
        ("POST", "/api/v1/agents/{agent_id}/tools/{tool_id}/run", "run_tool", None),
        ("POST", "/internal/evals/{agent_id}/chat", "chat_with_agent_internal", None),
        ("POST", "/internal/evals/{agent_id}/goal-turn", "run_goal_turn_internal", None),
    }
)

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


def test_supported_capability_route_contract(route_tuples: set[tuple[str, str, str, str | None]]) -> None:
    """Only reflection remains on the direct capability route surface."""
    assert (
        "POST",
        "/api/v1/agents/{agent_id}/reflect",
        "call_reflection_capability",
        None,
    ) in route_tuples
    assert (
        "POST",
        "/api/v1/agent/{id}/capability/plan",
        "call_planning_capability",
        None,
    ) not in route_tuples
    assert (
        "POST",
        "/api/v1/agent/{id}/capability/retrieve",
        "call_retrieval_capability",
        None,
    ) not in route_tuples


def test_wiki_search_route_contract(route_tuples: set[tuple[str, str, str, str | None]]) -> None:
    """The authenticated global Wiki search route is part of the mounted API surface."""
    assert (
        "GET",
        "/api/v1/wiki/search",
        "search_wiki_endpoint",
        None,
    ) in route_tuples


def test_wiki_atomic_move_route_contract(route_tuples: set[tuple[str, str, str, str | None]]) -> None:
    """Atomic wiki moves remain mounted as one POST operation."""
    assert (
        "POST",
        "/api/v1/wiki/page/move",
        "move_wiki_page_endpoint",
        None,
    ) in route_tuples


def test_knowledge_base_refresh_status_route_contract(
    route_tuples: set[tuple[str, str, str, str | None]],
) -> None:
    """Durable refresh status remains a distinct GET route under the KB."""
    assert (
        "GET",
        "/api/v1/knowledge-bases/{knowledge_base_id}/refresh/{job_id}",
        "get_knowledge_base_refresh_status",
        None,
    ) in route_tuples


def test_llm_helper_assignment_route_contract(
    route_tuples: set[tuple[str, str, str, str | None]],
) -> None:
    assert (
        "PUT",
        "/api/v1/llm/config/helper-models",
        "set_llm_helper_models",
        None,
    ) in route_tuples


def test_scheduled_job_routes_remain_on_internal_surface(
    route_tuples: set[tuple[str, str, str, str | None]],
) -> None:
    """Machine-only scheduled-job routes must not inherit the customer API prefix."""
    assert (
        "GET",
        "/internal/scheduled-jobs",
        "list_scheduled_jobs_internal",
        None,
    ) in route_tuples
    assert (
        "POST",
        "/internal/scheduled-jobs/{job_type}/activate",
        "activate_scheduled_job_internal",
        None,
    ) in route_tuples
    assert not any(path.startswith("/api/v1/internal/scheduled-jobs") for _, path, _, _ in route_tuples)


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
