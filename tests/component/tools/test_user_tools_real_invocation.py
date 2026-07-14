"""Real-invocation coverage for the user resolver tool family (W2.6 first family).

These tests exercise ``tools/users/user_tools.py`` via the framework's full
``Tool.run()`` dispatch path — parameter parsing, schema validation, tool
execution, result serialization, and event emission. Only the outbound HTTP
call to the GraphQL API is faked, and it's faked at the ``httpx`` transport
layer so the real ``GraphQLClient.execute()`` code path (auth precedence,
profile resolution, JSON parsing, GraphQL error handling) still runs.

Intent:
- DB/tool code are REAL — no monkeypatching of ``resolve_users``,
  ``fetch_users``, or ``match_users_by_name``.
- Dispatch goes through the real ``Tool.run`` coroutine so plumbing bugs
  (schema validation, event ordering, error wrapping) surface here and not
  in production.
- The GraphQL wire is faked with ``httpx.MockTransport`` so tests are
  deterministic and don't depend on the ``api`` service (port 4000) being up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
from typing import Any

import httpx
import pytest

from framework import base_client
from framework.base_client import BaseClientSingleton
from framework.context.tool_context import clear_context
from framework.models.executable import Event, EventType
from framework.services.graphql_client import GraphQLClient, GraphQLProfile
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.users import user_tools

# Matches the existing tests/component/* convention; component tests mark
# themselves so the runner can filter by scope.
pytestmark = [pytest.mark.component, pytest.mark.medium]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def resolve_users_tool() -> Tool:
    """Return the real ``resolve_users`` Tool instance registered at import time."""
    return user_tools.resolve_users.get()


@pytest.fixture(autouse=True)
def _restore_graphql_singleton():
    """Snapshot and restore the ``graphql`` client registry entry.

    ``framework.base_client._client_registry`` is module-global and populated
    at import time. Tests replace its entry to inject a ``MockTransport``; we
    restore the original singleton after each test so later tests (and the
    rest of the suite) see a clean state.
    """
    original_singleton = base_client._client_registry.get("graphql")
    try:
        yield
    finally:
        if original_singleton is not None:
            base_client._client_registry["graphql"] = original_singleton
        else:
            base_client._client_registry.pop("graphql", None)


class _PrebuiltClientSingleton(BaseClientSingleton[GraphQLClient]):
    """Test-only ``BaseClientSingleton`` that hands back a pre-built client.

    The real ``GraphQLClientSingleton`` is wrapped by the ``@client`` decorator
    into a function (so it can't be sub-classed). To inject our mock-transport
    client into the registry, we side-step the decorator and register a
    plain ``BaseClientSingleton`` whose ``_initialize`` is a no-op because the
    instance is supplied at construction time.
    """

    def __init__(self, client: GraphQLClient) -> None:
        super().__init__(GraphQLClient, name="graphql")
        self._instance = client
        self._is_initialized = True

    async def _initialize(self) -> None:  # pragma: no cover — never reached
        return None


@asynccontextmanager
async def _install_graphql_mock(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    base_url: str = "https://test.graphql.invalid/graphql",
    bearer_token: str = "test-bearer-token",
) -> AsyncIterator[list[httpx.Request]]:
    """Install a mock ``GraphQLClient`` into the registry for the duration of a test.

    Records every request the handler receives so tests can assert on the
    operation name, query body, and headers the tool emits. Implemented as an
    ``async`` context manager so teardown can ``await`` the ``AsyncClient.aclose()``
    without juggling event loops.
    """
    captured: list[httpx.Request] = []

    def _recording_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    client = GraphQLClient.__new__(GraphQLClient)
    client._profiles = {"default": GraphQLProfile(base_url=base_url, bearer_token=bearer_token)}
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_recording_handler))

    base_client._client_registry["graphql"] = _PrebuiltClientSingleton(client)

    try:
        yield captured
    finally:
        await client._http_client.aclose()


def _graphql_ok(data: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    """Build a handler that returns a canned 200 GraphQL success payload."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": data})

    return handler


def _graphql_http_error(
    status_code: int,
    body: dict[str, Any],
) -> Callable[[httpx.Request], httpx.Response]:
    """Build a handler that returns a non-2xx HTTP response (simulates infra failure)."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    return handler


@pytest.fixture(autouse=True)
def _isolated_tool_context():
    """Clear tool-context vars between tests so bearer/tenant bleed can't mask bugs."""
    clear_context()
    yield
    clear_context()


async def _collect_events(tool: Tool, payload: dict[str, Any]) -> list[Event]:
    """Drive ``tool.run`` to completion and collect every emitted event."""
    events: list[Event] = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_157"),
        input=json.dumps(payload),
        stream=False,
        verbose=False,
    ):
        events.append(event)
    return events


def _terminal_result(events: list[Event]) -> Any:
    """Extract the END event's ``result`` payload — fails loud if missing."""
    end_events = [e for e in events if e.type == EventType.END]
    assert len(end_events) == 1, f"expected exactly one END event, got {len(end_events)}: {events}"
    content = end_events[-1].content
    assert isinstance(content, dict), f"END content must be dict, got {type(content)}"
    return content.get("result")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestResolveUsersValidation:
    """Input validation surfaces through the real dispatch path."""

    @pytest.mark.asyncio
    async def test_empty_names_list_surfaces_validation_error_event(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """Empty ``names`` list is rejected by the schema before the GraphQL
        call, surfacing as a structured validation ERROR event.
        """
        # Install a mock that *would* return one user so we can prove the tool
        # never reaches the GraphQL call when validation fails.
        async with _install_graphql_mock(_graphql_ok({"users": []})) as captured:
            events = await _collect_events(resolve_users_tool, {"names": []})

        error_events = [e for e in events if e.type == EventType.ERROR]
        assert len(error_events) == 1
        err_content = error_events[0].content
        assert isinstance(err_content, dict)
        assert err_content.get("error_type") == "ToolValidationError"
        assert "at least 1 item" in err_content.get("error_message", "")
        # Validation fails before the HTTP layer is touched.
        assert captured == []

    @pytest.mark.asyncio
    async def test_missing_names_argument_is_rejected_by_schema(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """``resolve_users`` declares ``names: list[str]`` with no default. The
        schema-level validator must reject an empty payload with a structured
        validation error, not crash on a TypeError at call time.
        """
        async with _install_graphql_mock(_graphql_ok({"users": []})) as captured:
            events = await _collect_events(resolve_users_tool, {})

        error_events = [e for e in events if e.type == EventType.ERROR]
        assert len(error_events) == 1
        err_content = error_events[0].content
        assert isinstance(err_content, dict)
        assert err_content.get("error_type") == "ToolValidationError"
        # Schema rejection happens before any HTTP call.
        assert captured == []

    @pytest.mark.asyncio
    async def test_wrong_type_for_names_is_rejected_by_schema(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """Passing a string instead of a list is caught by schema validation."""
        async with _install_graphql_mock(_graphql_ok({"users": []})) as captured:
            events = await _collect_events(resolve_users_tool, {"names": "alex@example.com"})

        error_events = [e for e in events if e.type == EventType.ERROR]
        assert len(error_events) == 1
        err_content = error_events[0].content
        assert isinstance(err_content, dict)
        assert err_content.get("error_type") == "ToolValidationError"
        assert captured == []


class TestResolveUsersHappyPath:
    """Realistic end-to-end resolution with a faked GraphQL transport."""

    @pytest.mark.asyncio
    async def test_resolves_by_email_full_name_and_unique_first_name(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        users_payload = {
            "users": [
                {
                    "userId": "u-1",
                    "email": "alex@example.com",
                    "firstName": "Alex",
                    "lastName": "Smith",
                },
                {
                    "userId": "u-2",
                    "email": "jamie@example.com",
                    "firstName": "Jamie",
                    "lastName": "Rivera",
                },
                {
                    "userId": "u-3",
                    "email": "pat@example.com",
                    "firstName": "Pat",
                    "lastName": "Stone",
                },
            ]
        }

        # Seed bearer+tenant context the way a real request would, so the auth
        # branches in GraphQLClient.execute actually exercise.
        set_full_context_fixture(
            bearer_token="test-user-bearer",
            tenant_id="tenant-abc",
            user_id=canonical_test_user_id("auth0|test-user"),
        )

        async with _install_graphql_mock(_graphql_ok(users_payload)) as captured:
            events = await _collect_events(
                resolve_users_tool,
                {"names": ["ALEX@EXAMPLE.COM", "Jamie Rivera", "Pat"]},
            )

        # Happy path emits START, DELTA, END — no ERROR.
        assert not any(e.type == EventType.ERROR for e in events)
        assert any(e.type == EventType.START for e in events)

        result = _terminal_result(events)
        assert result == {
            "resolved": [
                {
                    "input": "ALEX@EXAMPLE.COM",
                    "userId": "u-1",
                    "email": "alex@example.com",
                    "firstName": "Alex",
                    "lastName": "Smith",
                },
                {
                    "input": "Jamie Rivera",
                    "userId": "u-2",
                    "email": "jamie@example.com",
                    "firstName": "Jamie",
                    "lastName": "Rivera",
                },
                {
                    "input": "Pat",
                    "userId": "u-3",
                    "email": "pat@example.com",
                    "firstName": "Pat",
                    "lastName": "Stone",
                },
            ],
            "ambiguous": [],
            "unresolved": [],
        }

        # The request actually went out and carried the right operation name,
        # the expected Users query, and the user's bearer token.
        assert len(captured) == 1
        sent = captured[0]
        body = json.loads(sent.content)
        assert body["operationName"] == "Users"
        assert "query Users" in body["query"]
        assert sent.headers["authorization"] == "Bearer test-user-bearer"

    @pytest.mark.asyncio
    async def test_bearer_token_override_on_request_beats_profile_token(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """When the request context has a bearer token, it must be forwarded
        verbatim. The profile's static token is only a fallback.
        """
        set_full_context_fixture(
            bearer_token="override-bearer-for-this-request",
            tenant_id="tenant-abc",
            user_id=canonical_test_user_id("auth0|override-user"),
        )
        async with _install_graphql_mock(
            _graphql_ok({"users": [{"userId": "u-1", "email": "a@b.com"}]}),
            bearer_token="static-profile-token",
        ) as captured:
            await _collect_events(resolve_users_tool, {"names": ["a@b.com"]})

        assert len(captured) == 1
        assert captured[0].headers["authorization"] == "Bearer override-bearer-for-this-request"


class TestResolveUsersEdgeCases:
    """Exercise the three edge cases the REVIEW plan calls out: empty result,
    multiple matches, and missing optional fields.
    """

    @pytest.mark.asyncio
    async def test_empty_user_directory_marks_all_inputs_unresolved(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        async with _install_graphql_mock(_graphql_ok({"users": []})):
            events = await _collect_events(
                resolve_users_tool,
                {"names": ["Alex Smith", "jamie@example.com"]},
            )

        result = _terminal_result(events)
        assert result == {
            "resolved": [],
            "ambiguous": [],
            "unresolved": ["Alex Smith", "jamie@example.com"],
        }

    @pytest.mark.asyncio
    async def test_ambiguous_first_name_returns_candidates(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """Two users share the same first name, so a bare first-name input
        must return candidates — picking one silently would be a correctness
        bug, and callers need the candidate list without another lookup.
        """
        users_payload = {
            "users": [
                {
                    "userId": "u-1",
                    "email": "alex.one@example.com",
                    "firstName": "Alex",
                    "lastName": "Smith",
                },
                {
                    "userId": "u-2",
                    "email": "alex.two@example.com",
                    "firstName": "Alex",
                    "lastName": "Jones",
                },
            ]
        }
        async with _install_graphql_mock(_graphql_ok(users_payload)):
            events = await _collect_events(resolve_users_tool, {"names": ["Alex"]})

        result = _terminal_result(events)
        assert result["resolved"] == []
        assert result["ambiguous"] == [
            {
                "input": "Alex",
                "candidates": [
                    {
                        "user_id": "u-1",
                        "email": "alex.one@example.com",
                        "first_name": "Alex",
                        "last_name": "Smith",
                    },
                    {
                        "user_id": "u-2",
                        "email": "alex.two@example.com",
                        "first_name": "Alex",
                        "last_name": "Jones",
                    },
                ],
            }
        ]
        assert result["unresolved"] == []

    @pytest.mark.asyncio
    async def test_users_missing_optional_fields_still_match_by_email(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """Users without firstName/lastName should still be findable by email,
        and the resolved entry carries whatever fields the backend returned
        (even when None).
        """
        users_payload = {
            "users": [
                {
                    "userId": "u-1",
                    "email": "ghost@example.com",
                    # firstName / lastName intentionally missing
                },
            ]
        }
        async with _install_graphql_mock(_graphql_ok(users_payload)):
            events = await _collect_events(
                resolve_users_tool,
                {"names": ["ghost@example.com"]},
            )

        result = _terminal_result(events)
        assert result == {
            "resolved": [
                {
                    "input": "ghost@example.com",
                    "userId": "u-1",
                    "email": "ghost@example.com",
                    "firstName": None,
                    "lastName": None,
                }
            ],
            "ambiguous": [],
            "unresolved": [],
        }

    @pytest.mark.asyncio
    async def test_graphql_drops_entries_without_user_id_before_matching(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """``fetch_users`` filters out malformed rows (missing/blank userId,
        non-dict entries) — the matcher should never see them. If one slipped
        through, ``match["userId"]`` would KeyError.
        """
        users_payload = {
            "users": [
                {"userId": "u-1", "email": "real@example.com", "firstName": "Real", "lastName": "User"},
                {"userId": "", "email": "blank@example.com"},
                {"email": "no-id@example.com"},
                "not-a-dict",
            ]
        }
        async with _install_graphql_mock(_graphql_ok(users_payload)):
            events = await _collect_events(
                resolve_users_tool,
                {"names": ["real@example.com", "blank@example.com", "no-id@example.com"]},
            )

        result = _terminal_result(events)
        assert result["resolved"] == [
            {
                "input": "real@example.com",
                "userId": "u-1",
                "email": "real@example.com",
                "firstName": "Real",
                "lastName": "User",
            }
        ]
        assert result["ambiguous"] == []
        assert sorted(result["unresolved"]) == [
            "blank@example.com",
            "no-id@example.com",
        ]


class TestResolveUsersTransportFailures:
    """The tool must surface upstream GraphQL failures as ToolErrors, not
    swallow them or leak raw HTTP exceptions.
    """

    @pytest.mark.asyncio
    async def test_http_500_from_graphql_becomes_error_event(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """HTTP 500 from the GraphQL endpoint should propagate as a tool-level
        error event with the GraphQL context attached.
        """
        handler = _graphql_http_error(
            status_code=500,
            body={"errors": [{"message": "internal server explosion"}]},
        )
        async with _install_graphql_mock(handler):
            events = await _collect_events(resolve_users_tool, {"names": ["anyone"]})

        error_events = [e for e in events if e.type == EventType.ERROR]
        assert len(error_events) == 1
        err_content = error_events[0].content
        assert isinstance(err_content, dict)
        assert err_content.get("error_type") == "GRAPHQL_HTTP_ERROR"
        message = err_content.get("error_message", "")
        assert "500" in message or "internal server explosion" in message

    @pytest.mark.asyncio
    async def test_graphql_level_errors_in_200_response_become_error_event(
        self,
        resolve_users_tool: Tool,
    ) -> None:
        """Some GraphQL backends return HTTP 200 with an ``errors`` array —
        the client must still raise ToolError so the tool fails loudly.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"errors": [{"message": "field `users` is not accessible"}]},
            )

        async with _install_graphql_mock(handler):
            events = await _collect_events(resolve_users_tool, {"names": ["anyone"]})

        error_events = [e for e in events if e.type == EventType.ERROR]
        assert len(error_events) == 1
        err_content = error_events[0].content
        assert isinstance(err_content, dict)
        assert err_content.get("error_type") == "GRAPHQL_ERRORS"
        assert "field `users` is not accessible" in err_content.get("error_message", "")
