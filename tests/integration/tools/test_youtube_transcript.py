"""Integration contract for ``get_youtube_transcript`` executed through ``Tool.run``.

Each case runs against a real, freshly provisioned and bootstrapped tenant database. YouTube is replayed at the
``requests`` transport layer: ``HTTPAdapter.send`` serves the watch page, the innertube player response, and the
timedtext captions recorded on 2026-10-01 (``tests/fixtures/youtube/transcripts``). The recorded watch page keeps only
its innertube key and the player response only its playability status and caption tracks. ``LongTalk001`` is a
synthetic 20-minute caption track in the recorded structure, used to page through a transcript. The ``real_api`` case
reads live captions; transcripts need no API key.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid

import pytest
import pytest_asyncio
import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict

from agentflow_core import conversation_part_store
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.tools.youtube.youtube_tools import MAX_YOUTUBE_TRANSCRIPT_CHARS, get_youtube_transcript
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import build_execution_part_id
from agentflow_core.first_party.builtins.cached_result import get_cached_result
from agentflow_core.models.executable import Event, EventType
from agentflow_core.tool_results.result_bounding import tool_result_budget_tokens
from agentflow_core.tools.result_summarizers import CACHE_THRESHOLD, cache_large_result
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "youtube" / "transcripts"
_TENANT_PREFIX = "processing-test-youtube-transcript-"
_USER_ID = canonical_test_user_id("youtube-transcript-integration")
_ME_AT_THE_ZOO_TRANSCRIPT = (
    "[00:01] All right, so here we are, in front of the elephants the cool thing about these guys is that they have "
    "really... really really long trunks and that's cool (baaaaaaaaaaahhh!!) and that's pretty much all there is to "
    "say"
)


def _recorded(video_id: str) -> dict[str, Any]:
    return json.loads((_FIXTURES / f"{video_id}.json").read_text())


def _response(request: requests.PreparedRequest, status: int, body: str, content_type: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body.encode("utf-8")
    response.headers = CaseInsensitiveDict({"Content-Type": content_type})
    response.encoding = "utf-8"
    response.url = str(request.url)
    response.request = request
    return response


class RecordedYouTubeWeb:
    """Route watch, player, and timedtext requests to recorded bodies; overrides replace a route's response."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.overrides: dict[str, tuple[int, str]] = {}

    def send(self, request: requests.PreparedRequest) -> requests.Response:
        url = urlparse(str(request.url))
        self.requests.append(f"{request.method} {url.path}")
        if url.path == "/watch":
            route, video_id = "watch", parse_qs(url.query)["v"][0]
        elif url.path == "/youtubei/v1/player":
            route, video_id = "player", json.loads(request.body or b"{}")["videoId"]
        elif url.path == "/api/timedtext":
            route, video_id = "timedtext", parse_qs(url.query)["v"][0]
        else:
            raise AssertionError(f"Unexpected YouTube request: {request.method} {request.url}")
        if route in self.overrides:
            status, body = self.overrides[route]
            return _response(request, status, body, "text/plain")
        recorded = _recorded(video_id)
        if route == "watch":
            return _response(request, 200, recorded["watch_html"], "text/html; charset=utf-8")
        if route == "player":
            return _response(request, 200, json.dumps(recorded["player"]), "application/json")
        language = parse_qs(url.query)["lang"][0]
        return _response(request, 200, recorded["timedtext"][language], "text/xml; charset=utf-8")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def transcript_tenant() -> AsyncIterator[str]:
    """Provision, migrate, and bootstrap one disposable tenant database."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("YouTube transcript integration tests require DATABASE_URL for disposable tenant databases")
    clear_context()
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    try:
        async with tenant_context(name):
            await bootstrap_tenant(await get_database())
        yield name
    finally:
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


@pytest.fixture
def youtube_web(monkeypatch: pytest.MonkeyPatch) -> RecordedYouTubeWeb:
    recorded = RecordedYouTubeWeb()
    send: Callable[..., requests.Response] = lambda _adapter, request, **_kwargs: recorded.send(request)  # noqa: E731
    monkeypatch.setattr(HTTPAdapter, "send", send)
    return recorded


async def _run(transcript_tenant: str, arguments: dict[str, Any], *, conversation_id: str | None = None) -> list[Event]:
    async with tenant_context(transcript_tenant):
        runtime = build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("transcript-call"),
            tenant_id=transcript_tenant,
            user_id=_USER_ID,
            agent_id="MainAgent",
            conversation_id=conversation_id,
        )
        return [event async for event in get_youtube_transcript.get().run(arguments, runtime=runtime)]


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


@pytest.mark.parametrize(
    "video_ref",
    [
        "jNQXAC9IVRw",
        "https://www.youtube.com/watch?v=jNQXAC9IVRw&t=4s",
        "https://youtu.be/jNQXAC9IVRw?si=abc",
        "https://www.youtube.com/shorts/jNQXAC9IVRw",
        "https://music.youtube.com/watch?v=jNQXAC9IVRw",
    ],
)
async def test_get_youtube_transcript_returns_the_typed_transcript_for_each_reference_form(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
    video_ref: str,
) -> None:
    """Fails when the result contract drifts or a supported URL form does not resolve to its video ID."""
    result = _final_result(await _run(transcript_tenant, {"video_url_or_id": video_ref}))

    assert result == {
        "videoId": "jNQXAC9IVRw",
        "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        "language_code": "en",
        "is_generated": False,
        "transcript": _ME_AT_THE_ZOO_TRANSCRIPT,
        "truncated": False,
        "total_chars": len(_ME_AT_THE_ZOO_TRANSCRIPT),
        "next_start_seconds": None,
        "duration_seconds": 19,
        "content_trust": "untrusted_web",
    }
    assert youtube_web.requests == ["GET /watch", "POST /youtubei/v1/player", "GET /api/timedtext"]


async def test_get_youtube_transcript_pages_with_the_cursor_without_gaps_or_repeats(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
) -> None:
    """Fails when following next_start_seconds repeats, skips, or reorders a paragraph, or the counts disagree."""
    pages = [_final_result(await _run(transcript_tenant, {"video_url_or_id": "LongTalk001", "max_chars": 4000}))]
    while pages[-1]["next_start_seconds"] is not None:
        assert pages[-1]["truncated"] is True
        cursor = pages[-1]["next_start_seconds"]
        pages.append(
            _final_result(
                await _run(
                    transcript_tenant, {"video_url_or_id": "LongTalk001", "max_chars": 4000, "start_seconds": cursor}
                )
            )
        )

    assert len(pages) >= 5
    assert pages[-1]["truncated"] is False
    paragraphs = [line for page in pages for line in page["transcript"].split("\n")]
    numbers = [int(number) for paragraph in paragraphs for number in re.findall(r"Segment (\d{3})", paragraph)]
    assert numbers == list(range(1, 301))
    assert all(len(page["transcript"]) <= 4000 for page in pages)
    assert {page["total_chars"] for page in pages} == {len("\n".join(paragraphs))}
    assert {page["duration_seconds"] for page in pages} == {1201}
    assert paragraphs[1].startswith("[00:32] Segment 009 ")
    assert pages[1]["transcript"].startswith(f"[{pages[0]['next_start_seconds'] // 60:02d}:")


@pytest.mark.parametrize("caption_chars", [1500, MAX_YOUTUBE_TRANSCRIPT_CHARS + 1])
async def test_transcript_never_silently_discards_an_oversized_paragraph(
    transcript_tenant: str, youtube_web: RecordedYouTubeWeb, caption_chars: int
) -> None:
    caption = "x" * caption_chars + " END_OF_CAPTION"
    youtube_web.overrides["timedtext"] = (
        200,
        f'<transcript><text start="1.38" dur="16">{caption}</text></transcript>',
    )

    rejected = _error(await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw", "max_chars": 1000}))

    required_chars = len("[00:01] " + caption)
    if required_chars <= MAX_YOUTUBE_TRANSCRIPT_CHARS:
        assert rejected["error_type"] == "VALIDATION_ERROR"
        assert f"max_chars={required_chars}" in rejected["error_message"]
        page = _final_result(
            await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw", "max_chars": required_chars})
        )
        assert page["transcript"] == "[00:01] " + caption
        assert page["truncated"] is False
    else:
        assert rejected["error_type"] == "PROVIDER_ERROR"
        assert rejected["retryable"] is False


async def test_get_youtube_transcript_largest_page_is_cached_and_readable_through_get_cached_result(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
) -> None:
    """The largest recorded download survives its real saved execution and owned cache read."""
    arguments = {"video_url_or_id": "LongTalk001", "max_chars": MAX_YOUTUBE_TRANSCRIPT_CHARS}
    set_full_context_fixture(None, transcript_tenant, _USER_ID)
    try:
        async with tenant_context(transcript_tenant):
            agent = await AgentDefinitionStore(await get_database()).get_agent_by_name("MainAgent")
            assert agent is not None
            conversation = await ConversationService.create_conversation(
                owner_user_id=_USER_ID, agent_id=agent.id, title="transcript cache read"
            )
            root_id = RealTestDataFactory.create_unique_id("transcript-root")
            call_id = RealTestDataFactory.create_unique_id("transcript-call")
            async with standalone_conversation_writer(
                conversation_id=conversation.id,
                call_id=root_id,
                parent_call_id=None,
                user_id=_USER_ID,
                message_id=None,
                agent_id=agent.id,
            ) as run:
                assert run is not None
                with bind_response_root(root_id):
                    seq = await conversation_part_store.reserve_conversation_part_seq_block(
                        conversation.id, block_size=2
                    )
                    await ExecutionService.start_execution_part(
                        call_id,
                        conversation.id,
                        "get_youtube_transcript",
                        "tool_request",
                        arguments,
                        parent_call_id=root_id,
                        root_call_id=root_id,
                        seq=seq,
                    )
                    runtime = build_tool_runtime_context(
                        call_id=call_id,
                        parent_call_id=root_id,
                        root_call_id=root_id,
                        tenant_id=transcript_tenant,
                        user_id=_USER_ID,
                        agent_id=agent.id,
                        conversation_id=conversation.id,
                        result_model="anthropic/claude-sonnet-4-5",
                        result_budget_tokens=tool_result_budget_tokens("anthropic/claude-sonnet-4-5"),
                    )
                    page = _final_result(
                        [event async for event in get_youtube_transcript.get().run(arguments, runtime=runtime)]
                    )
                    assert MAX_YOUTUBE_TRANSCRIPT_CHARS - 1000 < len(page["transcript"]) <= MAX_YOUTUBE_TRANSCRIPT_CHARS
                    assert len(json.dumps(page)) >= CACHE_THRESHOLD
                    await ExecutionService.complete_execution_part(
                        build_execution_part_id(conversation.id, call_id),
                        output_data=page,
                        seq=seq + 1,
                    )
                    cached = await cache_large_result(
                        page,
                        "get_youtube_transcript",
                        conversation.id,
                        tool_call_id=call_id,
                        mode="threshold",
                    )
                    assert cached is not None
                    assert cached["summary"]["next_start_seconds"] == page["next_start_seconds"]
                    assert cached["summary"]["total_chars"] == page["total_chars"]
                    retrieval = replace(
                        runtime,
                        execution=replace(
                            runtime.execution, call_id=RealTestDataFactory.create_unique_id("cache-read")
                        ),
                    )
                    events = [
                        event
                        async for event in get_cached_result.get().run(
                            {"cache_id": cached["cache_id"]}, runtime=retrieval
                        )
                    ]
                    assert _final_result(events) == page
                    await drain_background_tasks()
                    assert await settle_conversation_run(run_id=run.id, status="completed") is None
    finally:
        clear_context()


async def test_get_youtube_transcript_lists_available_languages_when_none_match(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
) -> None:
    """Fails when a missing caption language hides the languages to retry with or leaks library prose."""
    error = _error(await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw", "languages": ["xh", "zu"]}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "YOUTUBE_TRANSCRIPT_UNAVAILABLE",
        False,
        "No captions in the requested languages; retry with one of details.available_languages.",
    )
    assert error["error_info"]["details"] == {
        "video_id": "jNQXAC9IVRw",
        "reason": "no_captions_in_requested_languages",
        "requested_languages": ["xh", "zu"],
        "available_languages": ["en", "de"],
    }
    assert "github" not in json.dumps(error)


async def test_get_youtube_transcript_reports_an_unavailable_video(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
) -> None:
    """Fails when a nonexistent video is not a non-retryable YOUTUBE_TRANSCRIPT_UNAVAILABLE with its reason."""
    error = _error(await _run(transcript_tenant, {"video_url_or_id": "AAAAAAAAAAA"}))

    assert (error["error_type"], error["retryable"]) == ("YOUTUBE_TRANSCRIPT_UNAVAILABLE", False)
    assert error["error_info"]["details"] == {"video_id": "AAAAAAAAAAA", "reason": "video_unavailable"}


@pytest.mark.parametrize(
    ("route", "status", "error_type", "retryable", "http_status"),
    [
        ("watch", 429, "YOUTUBE_TRANSCRIPT_BLOCKED", False, None),
        ("timedtext", 503, "PROVIDER_ERROR", True, 503),
        ("player", 500, "PROVIDER_ERROR", True, 500),
    ],
)
async def test_get_youtube_transcript_maps_provider_http_failures(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
    route: str,
    status: int,
    error_type: str,
    retryable: bool,
    http_status: int | None,
) -> None:
    """Fails when an IP block is retryable, or a YouTube 5xx is non-retryable or loses its status."""
    youtube_web.overrides[route] = (status, "upstream failure")

    error = _error(await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw"}))

    assert (error["error_type"], error["retryable"]) == (error_type, retryable)
    if http_status is not None:
        assert error["error_info"]["details"]["http_status"] == http_status


async def test_get_youtube_transcript_reports_bot_detection_as_blocked(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
) -> None:
    """Fails when YouTube's bot wall is reported as anything but a non-retryable YOUTUBE_TRANSCRIPT_BLOCKED."""
    youtube_web.overrides["player"] = (
        200,
        json.dumps(
            {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you’re not a bot"}}
        ),
    )

    error = _error(await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw"}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "YOUTUBE_TRANSCRIPT_BLOCKED",
        False,
        "YouTube refused transcript requests from this server; tell the user. Do not retry.",
    )


@pytest.mark.parametrize("route", ["player", "timedtext"])
async def test_transcript_malformed_provider_documents_are_retryable_provider_errors(
    transcript_tenant: str, youtube_web: RecordedYouTubeWeb, route: str
) -> None:
    youtube_web.overrides[route] = (200, "not a valid provider document")

    error = _error(await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw"}))

    assert (error["error_type"], error["retryable"]) == ("PROVIDER_ERROR", True)


async def test_get_youtube_transcript_rejects_a_start_past_the_last_caption(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
) -> None:
    """Fails when a cursor past the end returns an empty success instead of a VALIDATION_ERROR."""
    error = _error(await _run(transcript_tenant, {"video_url_or_id": "jNQXAC9IVRw", "start_seconds": 60}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "VALIDATION_ERROR",
        False,
        "start_seconds=60 is past the last caption (the video lasts 19 s).",
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"video_url_or_id": "https://vimeo.com/76979871"},
        {"video_url_or_id": " jNQXAC9IVRw"},
        {"video_url_or_id": "jNQXAC9IVRw", "languages": ["en", "en"]},
        {"video_url_or_id": "jNQXAC9IVRw", "languages": ["not a code"]},
        {"video_url_or_id": "jNQXAC9IVRw", "max_chars": MAX_YOUTUBE_TRANSCRIPT_CHARS + 1},
        {"video_url_or_id": "jNQXAC9IVRw", "start_seconds": -1},
        {"video_url_or_id": "https://[broken/"},
    ],
)
async def test_get_youtube_transcript_rejects_invalid_arguments_before_calling_youtube(
    transcript_tenant: str,
    youtube_web: RecordedYouTubeWeb,
    arguments: dict[str, Any],
) -> None:
    """Fails when a non-YouTube URL, padded or duplicate input, or an out-of-range page reaches YouTube."""
    error = _error(await _run(transcript_tenant, arguments))

    assert error["retryable"] is False
    assert error["error_type"] in {"ToolValidationError", "VALIDATION_ERROR"}
    assert youtube_web.requests == []


@pytest.mark.real_api
async def test_get_youtube_transcript_live_reads_captions(transcript_tenant: str) -> None:
    """Fails when live captions no longer parse into the transcript contract."""
    result = _final_result(
        await _run(transcript_tenant, {"video_url_or_id": "https://www.youtube.com/watch?v=jNQXAC9IVRw"})
    )

    assert result["videoId"] == "jNQXAC9IVRw"
    assert result["language_code"] == "en"
    assert "trunks" in result["transcript"]
    assert result["truncated"] is False
    assert result["next_start_seconds"] is None
