"""Integration contract for ``search_youtube_videos`` and ``list_youtube_videos`` executed through ``Tool.run``.

Each case runs against real, freshly provisioned and bootstrapped tenant databases with the tenant's YouTube key
stored through ``TenantExternalApiKeyService``. The YouTube Data API is replayed at the HTTP transport layer: an
``httpx.MockTransport`` backs the shared ``YouTubeClient`` and serves bodies recorded from the live API on
2026-10-01 (``tests/fixtures/youtube/data_api``). ``error_403_quota_exceeded.json`` follows Google's documented
quotaExceeded error body, since a live quota failure cannot be provoked on demand. The ``real_api`` cases call the
live API with the platform ``GOOGLE_API_KEY``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
import json
import os
from pathlib import Path
from typing import Any
import uuid

import httpx
import pytest
import pytest_asyncio

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.tools.youtube.client_singleton import (
    YOUTUBE_INTEGRATION_ID,
    YouTubeClient,
    get_youtube_client,
)
from agentflow_core.bundled.tools.youtube.youtube_tools import list_youtube_videos, search_youtube_videos
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.models.executable import Event, EventType
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.session_database import clone_migrated_tenant
from tests.fixtures.workspace_keys import connection_encryption_key, delete_workspace_key, store_workspace_key
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
    pytest.mark.usefixtures("short_retry_backoff"),
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "youtube" / "data_api"
_TENANT_PREFIX = "processing-test-youtube-api-"
_USER_ID = canonical_test_user_id("youtube-data-api-integration")
_LIVE_GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
_TEST_ENCRYPTION_KEY = "6a" * 32
_PGVECTOR_IDS = ["uuV2Y3Nhe9Y", "n75_dJi2u0o", "N8RkEGVRe7I", "bJUakEQYqxI", "z8ec202IjG8"]


def _recorded(name: str) -> dict[str, Any]:
    return json.loads((_FIXTURES / name).read_text())


class RecordedYouTube:
    """Serve queued recorded responses and record every request the client sends."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.gate: asyncio.Event | None = None
        self._responses: deque[Callable[[], httpx.Response]] = deque()
        self._request_seen = asyncio.Condition()

    def reply(self, status: int, body: dict[str, Any] | str, *, times: int = 1) -> None:
        for _ in range(times):
            if isinstance(body, str):
                self._responses.append(lambda body=body: httpx.Response(status, text=body))
            else:
                self._responses.append(lambda body=body: httpx.Response(status, json=body))

    async def wait_for_requests(self, count: int) -> None:
        async with asyncio.timeout(10), self._request_seen:
            await self._request_seen.wait_for(lambda: len(self.requests) >= count)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        async with self._request_seen:
            self._request_seen.notify_all()
        if self.gate is not None:
            await self.gate.wait()
        if not self._responses:
            raise AssertionError(f"Unexpected YouTube request #{len(self.requests)}: {request.url}")
        return self._responses.popleft()()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def youtube_tenants() -> AsyncIterator[tuple[str, str]]:
    """Provision, migrate, and bootstrap two disposable tenant databases."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("YouTube integration tests require DATABASE_URL for disposable tenant databases")
    provisioner = TenantProvisioner()
    created: list[str] = []
    try:
        for _ in range(2):
            tenant = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
            await clone_migrated_tenant(tenant)
            created.append(tenant)
            async with tenant_context(tenant):
                await bootstrap_tenant(await get_database())
        yield created[0], created[1]
    finally:
        for tenant in created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)


@pytest.fixture(scope="module", autouse=True)
def _tenant_credential_encryption() -> Any:
    """Give tenant credential storage a test-owned encryption key."""
    with connection_encryption_key(_TEST_ENCRYPTION_KEY):
        yield


@pytest.fixture(autouse=True)
def _no_platform_youtube_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a tenant-stored key may authorize a request."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)


async def _store_key(tenant: str, key: str) -> None:
    await store_workspace_key(tenant, YOUTUBE_INTEGRATION_ID, {"api_key": key})


async def _delete_key(tenant: str) -> None:
    await delete_workspace_key(tenant, YOUTUBE_INTEGRATION_ID)


@pytest_asyncio.fixture(loop_scope="module")
async def tenant_key(youtube_tenants: tuple[str, str]) -> AsyncIterator[str]:
    """A YouTube key stored for the first tenant only."""
    key = f"yt-test-{uuid.uuid4().hex[:16]}"
    await _store_key(youtube_tenants[0], key)
    yield key
    await _delete_key(youtube_tenants[0])


@pytest_asyncio.fixture(loop_scope="module")
async def youtube() -> AsyncIterator[RecordedYouTube]:
    recorded = RecordedYouTube()
    client = await get_youtube_client()
    previous = client._client
    client._client = httpx.AsyncClient(base_url=YouTubeClient.BASE_URL, transport=httpx.MockTransport(recorded.handle))
    try:
        yield recorded
    finally:
        await client._client.aclose()
        client._client = previous


async def _run(tool: Any, tenant: str, arguments: dict[str, Any]) -> list[Event]:
    async with tenant_context(tenant):
        runtime = build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("youtube-call"),
            tenant_id=tenant,
            user_id=_USER_ID,
            agent_id="MainAgent",
        )
        return [event async for event in tool.get().run(arguments, runtime=runtime)]


def _final_result(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    results = [event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, dict)]
    assert len(results) == 1
    return results[0]


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return errors[0]


def _unique_query(topic: str) -> str:
    return f"{topic} {uuid.uuid4().hex[:8]}"


_ME_AT_THE_ZOO_ROW = {
    "videoId": "jNQXAC9IVRw",
    "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
    "title": "Me at the zoo",
    "description": (
        "Microplastics are accumulating in human brains at an alarming rate\n"
        "https://www.youtube.com/watch?v=0PT5c1z3LL8\n\n"
        "“Nanoplastics and Human Health” with Matthew J Campen, PhD, MSPH\n"
        "https://www.youtube.com/watch?v=RRBN_4L09Mg\n\n"
        "00:00 Intro\n00:05 The cool thing\n00:17 End"
    ),
    "publishedAt": "2005-04-24T03:31:52Z",
    "channelTitle": "jawed",
    "thumbnail": "https://i.ytimg.com/vi/jNQXAC9IVRw/mqdefault.jpg",
    "duration": "PT19S",
    "statistics": {"viewCount": 439017736, "likeCount": 19973205, "commentCount": 10632086},
}


async def test_list_youtube_videos_returns_typed_rows_and_names_missing_ids_in_one_request(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when the row contract drifts, a missing ID is dropped silently, or the batch costs more than one GET."""
    youtube.reply(200, _recorded("videos_jNQXAC9IVRw_9bZkp7q1YYo_kJQP7kiw5Fk.json"))

    result = _final_result(
        await _run(
            list_youtube_videos, youtube_tenants[0], {"video_ids": ["jNQXAC9IVRw", "9bZkp7q1YYo", "kJQP7kiw5Fk"]}
        )
    )

    assert set(result) == {"videos", "missing_video_ids", "content_trust"}
    assert result["content_trust"] == "untrusted_web"
    assert result["missing_video_ids"] == ["9bZkp7q1YYo"]
    assert [video["videoId"] for video in result["videos"]] == ["jNQXAC9IVRw", "kJQP7kiw5Fk"]
    assert result["videos"][0] == _ME_AT_THE_ZOO_ROW
    despacito = result["videos"][1]
    assert despacito["duration"] == "PT4M42S"
    assert despacito["statistics"] == {"viewCount": 9135283607, "likeCount": 56716150, "commentCount": 4396082}
    assert despacito["description"].endswith("... [truncated]")
    assert len(despacito["description"]) == 500 + len("... [truncated]")

    assert len(youtube.requests) == 1
    request = youtube.requests[0]
    assert request.url.path == "/youtube/v3/videos"
    assert dict(request.url.params) == {
        "part": "snippet,contentDetails,statistics",
        "id": "jNQXAC9IVRw,9bZkp7q1YYo,kJQP7kiw5Fk",
        "key": tenant_key,
    }


async def test_list_youtube_videos_reports_a_nonexistent_id_as_missing(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when an unknown ID disappears from the result instead of being listed in missing_video_ids."""
    youtube.reply(200, _recorded("videos_jNQXAC9IVRw_AAAAAAAAAAA.json"))

    result = _final_result(
        await _run(list_youtube_videos, youtube_tenants[0], {"video_ids": ["AAAAAAAAAAA", "jNQXAC9IVRw"]})
    )

    assert result["videos"] == [_ME_AT_THE_ZOO_ROW]
    assert result["missing_video_ids"] == ["AAAAAAAAAAA"]


@pytest.mark.parametrize(
    ("status", "fixture", "error_type", "retryable"),
    [
        (403, "error_403_quota_exceeded.json", "QUOTA_EXCEEDED", False),
        (400, "error_400_api_key_invalid.json", "CONFIGURATION_ERROR", False),
    ],
)
async def test_list_youtube_videos_maps_provider_rejections_without_retrying(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
    status: int,
    fixture: str,
    error_type: str,
    retryable: bool,
) -> None:
    """Fails when quota exhaustion or a rejected key is retried or reported under another discriminator."""
    youtube.reply(status, _recorded(fixture))

    error = _error(await _run(list_youtube_videos, youtube_tenants[0], {"video_ids": ["jNQXAC9IVRw"]}))

    assert (error["error_type"], error["retryable"]) == (error_type, retryable)
    assert error["error_info"]["tool_name"] == "list_youtube_videos"
    assert error["error_info"]["tool_display_name"] == "Get Video Details"
    expected_details = (
        {"integration_id": "youtube", "integration_display_name": "YouTube Data API"}
        if error_type == "CONFIGURATION_ERROR"
        else None
    )
    assert error["error_info"].get("details") == expected_details
    assert tenant_key not in json.dumps(error)
    assert len(youtube.requests) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "youtube#videoListResponse"},
        {"items": [{"id": "jNQXAC9IVRw", "snippet": {"title": "Me at the zoo"}}]},
        "<html>not json</html>",
    ],
)
async def test_list_youtube_videos_fails_loudly_on_a_malformed_provider_body(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
    body: dict[str, Any] | str,
) -> None:
    """Fails when a 200 that breaks the provider contract is reported as success or as an empty list."""
    youtube.reply(200, body)

    error = _error(await _run(list_youtube_videos, youtube_tenants[0], {"video_ids": ["jNQXAC9IVRw"]}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "PROVIDER_ERROR",
        True,
        "YouTube returned an unexpected response shape.",
    )


async def test_list_youtube_videos_recovers_when_the_retry_after_a_503_succeeds(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when a single transient 503 reaches the model instead of being absorbed by one retry."""
    youtube.reply(503, "backend unavailable")
    youtube.reply(200, _recorded("videos_jNQXAC9IVRw_AAAAAAAAAAA.json"))

    result = _final_result(await _run(list_youtube_videos, youtube_tenants[0], {"video_ids": ["jNQXAC9IVRw"]}))

    assert result["videos"] == [_ME_AT_THE_ZOO_ROW]
    assert len(youtube.requests) == 2


async def test_list_youtube_videos_without_a_key_is_a_configuration_error(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when a tenant without a key reaches YouTube, borrows another tenant's key, or names the wrong tool."""
    error = _error(await _run(list_youtube_videos, youtube_tenants[1], {"video_ids": ["jNQXAC9IVRw"]}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CONFIGURATION_ERROR",
        False,
        "No YouTube Data API key is configured for this workspace; tell the user an admin can add one in Integrations "
        "settings. Do not retry.",
    )
    assert error["error_info"]["tool_name"] == "list_youtube_videos"
    assert error["error_info"]["details"] == {
        "integration_id": "youtube",
        "integration_display_name": "YouTube Data API",
    }
    assert youtube.requests == []


@pytest.mark.parametrize(
    "video_ids",
    [
        ["not-a-video-id"],
        [" jNQXAC9IVRw"],
        ["jNQXAC9IVRw", "jNQXAC9IVRw"],
        [f"{index:011d}" for index in range(11)],
        [],
    ],
)
async def test_list_youtube_videos_rejects_invalid_ids_before_calling_youtube(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
    video_ids: list[str],
) -> None:
    """Fails when a malformed, duplicate, or over-limit ID list spends quota."""
    error = _error(await _run(list_youtube_videos, youtube_tenants[0], {"video_ids": video_ids}))

    assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False)
    assert youtube.requests == []


def _pgvector_rows() -> list[dict[str, Any]]:
    search = _recorded("search_pgvector_hnsw_index_date_5.json")
    details = {item["id"]: item for item in _recorded("videos_pgvector_search_details.json")["items"]}
    rows = []
    for item in search["items"]:
        video_id = item["id"]["videoId"]
        snippet = item["snippet"]
        rows.append(
            {
                "videoId": video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "title": snippet["title"],
                "description": snippet["description"],
                "publishedAt": snippet["publishedAt"],
                "channelTitle": snippet["channelTitle"],
                "thumbnail": snippet["thumbnails"]["medium"]["url"],
                "duration": details[video_id]["contentDetails"]["duration"],
                "viewCount": int(details[video_id]["statistics"]["viewCount"]),
            }
        )
    return rows


async def test_search_youtube_videos_returns_rows_with_duration_and_views_in_two_requests(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when search rows lose duration/viewCount, the request params drift, or enrichment costs more calls."""
    query = _unique_query("pgvector HNSW index")
    youtube.reply(200, _recorded("search_pgvector_hnsw_index_date_5.json"))
    youtube.reply(200, _recorded("videos_pgvector_search_details.json"))

    result = _final_result(
        await _run(search_youtube_videos, youtube_tenants[0], {"query": query, "limit": 5, "order": "date"})
    )

    assert result == {"results": _pgvector_rows(), "content_trust": "untrusted_web"}
    assert [row["duration"] for row in result["results"]] == ["PT3M20S", "PT36S", "PT1M39S", "PT3M22S", "PT1M19S"]
    assert len(youtube.requests) == 2
    search_request, details_request = youtube.requests
    assert search_request.url.path == "/youtube/v3/search"
    assert dict(search_request.url.params) == {
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": "5",
        "order": "date",
        "key": tenant_key,
    }
    assert details_request.url.path == "/youtube/v3/videos"
    assert dict(details_request.url.params) == {
        "part": "contentDetails,statistics",
        "id": ",".join(_PGVECTOR_IDS),
        "key": tenant_key,
    }


async def test_search_youtube_videos_reports_no_match_as_an_empty_list_without_a_details_call(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when an empty search is not success-with-[] or still spends a details request."""
    youtube.reply(200, {"kind": "youtube#searchListResponse", "items": []})

    result = _final_result(
        await _run(search_youtube_videos, youtube_tenants[0], {"query": _unique_query("zqxv plorbnik")})
    )

    assert result == {"results": [], "content_trust": "untrusted_web"}
    assert len(youtube.requests) == 1


async def test_search_youtube_videos_leaves_out_a_hit_youtube_no_longer_details(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when a hit without video details is returned without duration/views or fails the whole search."""
    details = _recorded("videos_pgvector_search_details.json")
    details["items"] = [item for item in details["items"] if item["id"] != "N8RkEGVRe7I"]
    youtube.reply(200, _recorded("search_pgvector_hnsw_index_date_5.json"))
    youtube.reply(200, details)

    result = _final_result(
        await _run(search_youtube_videos, youtube_tenants[0], {"query": _unique_query("pgvector"), "limit": 5})
    )

    assert [row["videoId"] for row in result["results"]] == [
        "uuV2Y3Nhe9Y",
        "n75_dJi2u0o",
        "bJUakEQYqxI",
        "z8ec202IjG8",
    ]


@pytest.mark.parametrize(
    ("search_status", "search_body", "details_status", "details_body", "error_type", "retryable", "requests"),
    [
        (200, {"kind": "youtube#searchListResponse"}, None, None, "PROVIDER_ERROR", True, 1),
        (
            200,
            {"items": [{"id": {"kind": "youtube#channel", "channelId": "UC1"}, "snippet": {}}]},
            None,
            None,
            "PROVIDER_ERROR",
            True,
            1,
        ),
        (403, "error_403_quota_exceeded.json", None, None, "QUOTA_EXCEEDED", False, 1),
        (
            400,
            {"error": {"code": 400, "message": "Invalid value", "errors": [{"reason": "invalidParameter"}]}},
            None,
            None,
            "VALIDATION_ERROR",
            False,
            1,
        ),
        (
            200,
            "search_pgvector_hnsw_index_date_5.json",
            403,
            "error_403_quota_exceeded.json",
            "QUOTA_EXCEEDED",
            False,
            2,
        ),
        (200, "search_pgvector_hnsw_index_date_5.json", 200, {"items": "nope"}, "PROVIDER_ERROR", True, 2),
    ],
)
async def test_search_youtube_videos_maps_provider_failures(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
    search_status: int,
    search_body: dict[str, Any] | str,
    details_status: int | None,
    details_body: dict[str, Any] | str | None,
    error_type: str,
    retryable: bool,
    requests: int,
) -> None:
    """Fails when a malformed body, quota exhaustion, or a rejected request on either call is not a typed failure."""
    youtube.reply(search_status, _recorded(search_body) if isinstance(search_body, str) else search_body)
    if details_status is not None and details_body is not None:
        youtube.reply(details_status, _recorded(details_body) if isinstance(details_body, str) else details_body)

    error = _error(await _run(search_youtube_videos, youtube_tenants[0], {"query": _unique_query("pgvector")}))

    assert (error["error_type"], error["retryable"]) == (error_type, retryable)
    assert error["error_info"]["tool_name"] == "search_youtube_videos"
    assert len(youtube.requests) == requests


async def test_search_youtube_videos_retries_a_503_once_then_reports_provider_error(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when a transient 503 is not retried exactly once before surfacing as a retryable PROVIDER_ERROR."""
    youtube.reply(503, "backend unavailable", times=2)

    error = _error(await _run(search_youtube_videos, youtube_tenants[0], {"query": _unique_query("pgvector")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "PROVIDER_ERROR",
        True,
        "YouTube API error: HTTP 503",
    )
    assert len(youtube.requests) == 2


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "pgvector", "limit": 21},
        {"query": "pgvector", "order": "popular"},
        {"query": " pgvector "},
        {"query": "x" * 201},
    ],
)
async def test_search_youtube_videos_rejects_invalid_arguments_before_calling_youtube(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
    arguments: dict[str, Any],
) -> None:
    """Fails when an out-of-range limit, unknown order, or padded query spends 101 quota units."""
    error = _error(await _run(search_youtube_videos, youtube_tenants[0], arguments))

    assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False)
    assert youtube.requests == []


async def test_search_youtube_videos_dedupes_identical_searches_within_one_tenant_only(
    youtube_tenants: tuple[str, str],
    tenant_key: str,
    youtube: RecordedYouTube,
) -> None:
    """Fails when identical searches pay twice, or when one tenant's key or results are reused for another."""
    tenant_a, tenant_b = youtube_tenants
    tenant_b_key = f"yt-test-{uuid.uuid4().hex[:16]}"
    await _store_key(tenant_b, tenant_b_key)
    query = _unique_query("pgvector HNSW index")
    arguments = {"query": query, "limit": 5, "order": "date"}
    youtube.gate = asyncio.Event()
    for _ in range(2):
        youtube.reply(200, _recorded("search_pgvector_hnsw_index_date_5.json"))
        youtube.reply(200, _recorded("videos_pgvector_search_details.json"))

    def start(tenant: str) -> Awaitable[list[Event]]:
        return asyncio.create_task(_run(search_youtube_videos, tenant, arguments))

    try:
        first_a = start(tenant_a)
        await youtube.wait_for_requests(1)
        second_a = start(tenant_a)
        only_b = start(tenant_b)
        await youtube.wait_for_requests(2)
        youtube.gate.set()
        results = [_final_result(events) for events in await asyncio.gather(first_a, second_a, only_b)]
        repeat_a = _final_result(await _run(search_youtube_videos, tenant_a, arguments))
    finally:
        await _delete_key(tenant_b)

    assert results[0] == results[1] == results[2] == repeat_a
    assert len(youtube.requests) == 4
    search_keys = sorted(
        request.url.params["key"] for request in youtube.requests if request.url.path.endswith("/search")
    )
    assert search_keys == sorted([tenant_key, tenant_b_key])


@pytest.mark.parametrize("source", ["list", "search", "details"])
async def test_youtube_rejects_malformed_provider_video_ids(
    youtube_tenants: tuple[str, str], tenant_key: str, youtube: RecordedYouTube, source: str
) -> None:
    malformed = "not-a-youtube-id"
    if source == "list":
        body = _recorded("videos_jNQXAC9IVRw_AAAAAAAAAAA.json")
        body["items"][0]["id"] = malformed
        youtube.reply(200, body)
        tool, arguments = list_youtube_videos, {"video_ids": ["jNQXAC9IVRw"]}
    else:
        search = _recorded("search_pgvector_hnsw_index_date_5.json")
        details = _recorded("videos_pgvector_search_details.json")
        if source == "search":
            search["items"][0]["id"]["videoId"] = malformed
        details["items"][0]["id"] = malformed
        youtube.reply(200, search)
        youtube.reply(200, details)
        tool, arguments = search_youtube_videos, {"query": _unique_query("bad provider id")}

    rejected = _error(await _run(tool, youtube_tenants[0], arguments))

    assert (rejected["error_type"], rejected["retryable"]) == ("PROVIDER_ERROR", True)
    assert len(youtube.requests) == (2 if source == "details" else 1)


async def test_cached_youtube_search_still_requires_the_current_workspace_key(
    youtube_tenants: tuple[str, str], tenant_key: str, youtube: RecordedYouTube
) -> None:
    youtube.reply(200, _recorded("search_pgvector_hnsw_index_date_5.json"))
    youtube.reply(200, _recorded("videos_pgvector_search_details.json"))
    arguments = {"query": _unique_query("revoked workspace credential")}
    assert _final_result(await _run(search_youtube_videos, youtube_tenants[0], arguments))["results"]
    await _delete_key(youtube_tenants[0])

    rejected = _error(await _run(search_youtube_videos, youtube_tenants[0], arguments))

    assert (rejected["error_type"], rejected["retryable"]) == ("CONFIGURATION_ERROR", False)
    assert len(youtube.requests) == 2


@pytest.mark.real_api
async def test_list_youtube_videos_live_reads_a_known_video(youtube_tenants: tuple[str, str]) -> None:
    """Fails when the live videos.list response no longer projects into the row contract."""
    if not _LIVE_GOOGLE_API_KEY:
        pytest.fail("The real_api YouTube cases require GOOGLE_API_KEY")
    await _store_key(youtube_tenants[0], _LIVE_GOOGLE_API_KEY)
    try:
        result = _final_result(
            await _run(list_youtube_videos, youtube_tenants[0], {"video_ids": ["dQw4w9WgXcQ", "AAAAAAAAAAA"]})
        )
    finally:
        await _delete_key(youtube_tenants[0])

    assert result["missing_video_ids"] == ["AAAAAAAAAAA"]
    (video,) = result["videos"]
    assert video["videoId"] == "dQw4w9WgXcQ"
    assert video["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert video["duration"] == "PT3M34S"
    assert video["statistics"]["viewCount"] > 1_000_000_000


@pytest.mark.real_api
async def test_search_youtube_videos_live_returns_enriched_rows(youtube_tenants: tuple[str, str]) -> None:
    """Fails when live search rows stop carrying a watch URL, duration, and integer view count."""
    if not _LIVE_GOOGLE_API_KEY:
        pytest.fail("The real_api YouTube cases require GOOGLE_API_KEY")
    await _store_key(youtube_tenants[0], _LIVE_GOOGLE_API_KEY)
    try:
        result = _final_result(
            await _run(search_youtube_videos, youtube_tenants[0], {"query": "postgresql tutorial", "limit": 3})
        )
    finally:
        await _delete_key(youtube_tenants[0])

    assert result["content_trust"] == "untrusted_web"
    assert 1 <= len(result["results"]) <= 3
    for row in result["results"]:
        assert row["url"] == f"https://www.youtube.com/watch?v={row['videoId']}"
        assert row["duration"].startswith("P")
        assert isinstance(row["viewCount"], int)
