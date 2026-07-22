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

The expected sets below freeze the current surface:
``EXPECTED_NON_DOC_ROUTE_COUNT`` non-doc mounted routes (plus the four
documentation routes when ``public_docs_enabled()`` is true), with the
agent-execution routes spread across the split modules.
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
        ("GET", "/internal/evals/runs/{run_id}", "get_eval_conversation_run_context", None),
        ("POST", "/api/v1/agent/context/preload", "preload_context", "preload_current_user_context"),
        ("POST", "/api/v1/agent/{id}/chat", "chat_with_agent", None),
        ("POST", "/api/v1/agent/{id}/prewarm", "prewarm_agent_cache", None),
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

# Number of distinct ``(method, path, name, operation_id)`` routes mounted on the
# ASGI app excluding the documentation routes. ``app/asgi.py`` only mounts the
# four doc routes (GET "/docs", GET "/docs/oauth2-redirect", GET "/redoc", GET
# "/openapi.json") when ``public_docs_enabled()`` is true, which depends on the
# ambient ``ENVIRONMENT`` — so the total surface is environment-dependent. Pin the
# stable, docs-independent base count here; the expected total adds the doc routes
# only when docs are enabled (see ``_expected_total_route_count``). The Slack
# HTTP Events delivery surface intentionally adds public non-doc routes:
# POST /api/v1/slack/events, POST /api/v1/slack/interactivity, and tenant-scoped
# equivalents under /api/v1/slack/tenants/{tenant_id}/*, plus the tenant-admin
# Slack control-plane routes. When you intentionally add or remove a non-doc
# route, bump this count to match. Runtime-scoped configuration adds the scoped
# admin control-plane routes and runtime auth exchange endpoint; goal runtime
# hardening adds continuation request and batch-control metadata endpoints.
# Mention manifests add the agent-scoped mention manifest route surface.
# Recent runtime changes add the conversation attention dismiss route, the
# cascading conversation-message delete route, two
# debug-gated conversation trace routes, and the artifact create-linear-issue
# route. Usage diagnostics add the admin budget enforcement reconciliation
# route. Cross-Wiki search and atomic page moves add two Wiki routes. Durable
# knowledge-base refresh adds the persisted refresh-status route. The prompt
# builder adds the sub-agent prompt-blocks config route. The blocks-only
# prompt teardown removed the four legacy import routes (root + sub-agent
# GET status / POST import), dropping the surface by four. Tenant-wide mention
# availability adds the mention-type enabled route. Eval run-context enrichment
# adds GET /internal/evals/runs/{run_id}. Durable knowledge-base creation adds
# capabilities, operation-list/detail, cancel, retry, and dismiss routes. Skill
# authoring adds the tenant-admin skill import-preview route.
# Artifact assignment authority removes the per-agent PATCH toggle, reducing
# the surface by one. Reviewed batch CRM writes add the artifact batch-apply
# route. Configurable data-object mentions replace the old source
# template catalog with data-object catalog and preview routes, adding one net route.
# Reviewed tool-backed drafts add two action routes plus one shared discard route.
# Custom artifact authoring adds the atomic draft-finalization route.
# Mention authoring adds tenant-scoped editor options and a diagnostic data-object
# catalog route.
# Guardrails activation adds four routes: the per-agent guardrail
# list/assign/detach trio (GET/PUT/DELETE /agents/{id}/guardrails[/{guardrail_id}])
# and the tenant catalog-availability toggle (PATCH
# /tenant/guardrails/{guardrail_id}/available).
# Tenant-wide knowledge-base availability adds one admin catalog toggle route.
# The block-defaults endpoint adds GET /agent/prompts/block-defaults for pre-create
# prompt composition.
EXPECTED_NON_DOC_ROUTE_COUNT = 414

# The doc routes ``app/asgi.py`` mounts when ``public_docs_enabled()`` is true.
_DOC_ROUTE_COUNT = 4


def _expected_total_route_count() -> int:
    """Expected total route surface for the current docs-enabled state."""
    from app.middleware.public_routes import public_docs_enabled

    return EXPECTED_NON_DOC_ROUTE_COUNT + (_DOC_ROUTE_COUNT if public_docs_enabled() else 0)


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
        "/api/v1/agent/{id}/capability/reflect",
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
        "/api/v1/knowledge-bases/{id}/refresh/{job_id}",
        "get_knowledge_base_refresh_status",
        None,
    ) in route_tuples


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


def test_total_mounted_route_count_matches_frozen_surface(route_tuples):
    """The mounted app must match the frozen total route surface."""
    expected = _expected_total_route_count()
    assert len(route_tuples) == expected, (
        f"expected {expected} routes, found {len(route_tuples)}; "
        "the endpoint split must preserve the full route surface"
    )
