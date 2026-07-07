"""Unit tests for the shared SSRF-safe URL fetcher in ``url_context.py``.

Both surfaces — the public coroutine ``fetch_url_text`` (used by
non-tool callers like brand autofill grounding) and the ``@tool``
``get_url_context`` (used by agents) — go through one
``_fetch_url_text_internal`` helper so the SSRF guard applies
uniformly. Agent-supplied URLs aren't trustier than service-supplied
URLs because agent context can be poisoned by untrusted document content.

The two surfaces differ only in failure shape: ``fetch_url_text`` drops
the reason and returns ``""`` (callers treat web grounding as
best-effort); ``get_url_context`` surfaces ``"Error: <reason>"`` in the
dict value so the LLM can pick a different source.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.tools.progress import DeclarativeProgressEmitter
from tools.research import url_context
from tools.research.url_context import fetch_url_text, get_url_context

pytestmark = pytest.mark.unit


class _FakeResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self.text = text


async def _fetch_returns(_session: Any, _url: str, **_kwargs: Any) -> _FakeResponse:
    return _FakeResponse(200, "<html><body><article>Hello world</article></body></html>")


def test_url_context_progress_sequence_has_no_divergent_artifact_default() -> None:
    artifact_default = get_artifact_default(url_context._URL_CONTEXT_ARTIFACT_TYPE)

    assert artifact_default is None or artifact_default.progress_updates == url_context._URL_CONTEXT_PROGRESS_UPDATES


@pytest.mark.asyncio
async def test_fetch_url_text_extracts_main_content() -> None:
    """Successful fetch + Trafilatura extract returns the article text."""
    with (
        patch(
            "tools.research.url_context.fetch_text_with_safe_redirects",
            new=AsyncMock(side_effect=_fetch_returns),
        ),
        patch(
            "tools.research.url_context.trafilatura.extract",
            return_value="Hello world",
        ),
    ):
        result = await fetch_url_text("https://example.com/article")

    assert result == "Hello world"


@pytest.mark.asyncio
async def test_fetch_url_text_returns_empty_on_unsafe_url() -> None:
    """SSRF-blocked URLs return ``""`` — brand autofill treats grounding
    as best-effort, so a refused fetch should not crash the pipeline."""
    with patch(
        "tools.research.url_context.fetch_text_with_safe_redirects",
        new=AsyncMock(side_effect=UnsafeUrlError("URL host resolves to a non-public address")),
    ):
        result = await fetch_url_text("http://169.254.169.254/latest/meta-data/")

    assert result == ""


@pytest.mark.asyncio
async def test_fetch_url_text_returns_empty_on_non_200_status() -> None:
    """A 404/5xx response returns ``""`` rather than the error body — the
    autofill prompt would otherwise pollute its grounding section with
    server-error HTML that the LLM can't use."""

    async def _fetch_404(_session: Any, _url: str, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(404, "<html><body>Not Found</body></html>")

    with patch(
        "tools.research.url_context.fetch_text_with_safe_redirects",
        new=AsyncMock(side_effect=_fetch_404),
    ):
        result = await fetch_url_text("https://example.com/missing")

    assert result == ""


@pytest.mark.asyncio
async def test_fetch_url_text_returns_empty_when_extract_yields_nothing() -> None:
    """Trafilatura returning ``None`` (no extractable content) shouldn't
    leak through as the literal string "None"."""
    with (
        patch(
            "tools.research.url_context.fetch_text_with_safe_redirects",
            new=AsyncMock(side_effect=_fetch_returns),
        ),
        patch(
            "tools.research.url_context.trafilatura.extract",
            return_value=None,
        ),
    ):
        result = await fetch_url_text("https://example.com/article")

    assert result == ""


@pytest.mark.asyncio
async def test_fetch_url_text_marks_truncation() -> None:
    """Trafilatura output is bounded to ``max_chars`` so a very long
    article doesn't blow out the prompt budget, and the returned text
    makes truncation explicit."""
    long_text = "x" * 50_000
    with (
        patch(
            "tools.research.url_context.fetch_text_with_safe_redirects",
            new=AsyncMock(side_effect=_fetch_returns),
        ),
        patch(
            "tools.research.url_context.trafilatura.extract",
            return_value=long_text,
        ),
    ):
        result = await fetch_url_text("https://example.com/article", max_chars=2_500)

    assert result == "x" * 2_500 + "\n[TRUNCATED at 2500 chars — page continues]"


@pytest.mark.asyncio
async def test_fetch_url_text_returns_empty_on_blank_url() -> None:
    """``""`` / falsy URL short-circuits before any fetch."""
    result = await fetch_url_text("")
    assert result == ""


@pytest.mark.asyncio
async def test_fetch_url_text_returns_empty_when_extract_raises() -> None:
    """Trafilatura can raise ``ValueError`` / ``TypeError`` / ``RuntimeError``
    on malformed HTML payloads — the old ``_fetch_and_parse`` caught those
    and returned a graceful error string. The collapsed helper must
    preserve that contract; otherwise a single bad page takes down brand
    autofill or the agent's get_url_context tool."""
    with (
        patch(
            "tools.research.url_context.fetch_text_with_safe_redirects",
            new=AsyncMock(side_effect=_fetch_returns),
        ),
        patch(
            "tools.research.url_context.trafilatura.extract",
            side_effect=RuntimeError("lxml parser blew up"),
        ),
    ):
        result = await fetch_url_text("https://example.com/article")

    assert result == ""


# ---------------------------------------------------------------------------
# get_url_context — the tool surface that shares the same fetcher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_url_context_uses_ssrf_safe_fetch() -> None:
    """The tool MUST go through the same SSRF-guarded fetch as
    ``fetch_url_text`` — agent-supplied URLs deserve the same protection
    because agent context can be poisoned by untrusted document content
    (KBs, web pages, document attachments)."""
    with (
        patch(
            "tools.research.url_context.fetch_text_with_safe_redirects",
            new=AsyncMock(side_effect=_fetch_returns),
        ),
        patch(
            "tools.research.url_context.trafilatura.extract",
            return_value="The article body",
        ),
    ):
        result = await get_url_context(["https://example.com/a", "https://example.com/b"])

    assert result == {
        "https://example.com/a": "The article body",
        "https://example.com/b": "The article body",
    }


@pytest.mark.asyncio
async def test_get_url_context_marks_truncated_content() -> None:
    long_text = "x" * (url_context.MAX_CONTENT_LENGTH + 1)
    with (
        patch(
            "tools.research.url_context.fetch_text_with_safe_redirects",
            new=AsyncMock(side_effect=_fetch_returns),
        ),
        patch(
            "tools.research.url_context.trafilatura.extract",
            return_value=long_text,
        ),
    ):
        result = await get_url_context(["https://example.com/long-article"])

    text = result["https://example.com/long-article"]
    marker = url_context.TRUNCATION_MARKER_TEMPLATE.format(max_chars=url_context.MAX_CONTENT_LENGTH)
    assert text == "x" * url_context.MAX_CONTENT_LENGTH + marker


@pytest.mark.asyncio
async def test_get_url_context_rejects_repaired_or_duplicate_urls() -> None:
    """URL lists are an exact contract: callers must pass clean, unique URLs."""
    from framework.exceptions import ToolError

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await get_url_context([" https://example.com/article "])

    with pytest.raises(ToolError, match="duplicates"):
        await get_url_context(["https://example.com/article", "https://example.com/article"])

    with pytest.raises(ToolError, match="must start with http:// or https://"):
        await get_url_context(["example.com/article"])


@pytest.mark.asyncio
async def test_get_url_context_surfaces_failure_reason_in_dict_value() -> None:
    """Per-URL failures land as ``"Error: <reason>"`` in the dict value
    so the LLM can decide whether to retry. ``""`` would collapse
    "no content" and "URL refused" into the same signal."""
    with patch(
        "tools.research.url_context.fetch_text_with_safe_redirects",
        new=AsyncMock(side_effect=UnsafeUrlError("URL host resolves to a non-public address")),
    ):
        result = await get_url_context(["http://169.254.169.254/latest/meta-data/"])

    assert result == {
        "http://169.254.169.254/latest/meta-data/": "Error: URL refused: URL host resolves to a non-public address",
    }


@pytest.mark.asyncio
async def test_get_url_context_rejects_empty_input() -> None:
    """Caller-side bug guard — empty list is a programming error, not a
    silent no-op (would otherwise return ``{}`` and the LLM would have
    no signal that nothing was fetched)."""
    from framework.exceptions import ToolError

    with pytest.raises(ToolError):
        await get_url_context([])


def test_get_url_context_wire_description_documents_caps() -> None:
    description = get_url_context.get().get_tool_definition()["function"]["description"]

    assert "up to 10 URLs" in description
    assert "15,000 chars" in description
    assert "truncation marker" in description
    assert "no extractable content" in description


def test_get_url_context_declares_progress_sequence() -> None:
    tool = get_url_context.get()

    assert [phrase.phase for phrase in tool.progress_updates] == [
        "fetching_urls",
        "reading_pages",
        "extracting_context",
        "preparing_context",
    ]
    assert [phrase.status for phrase in tool.progress_updates] == [
        "Fetching URL content...",
        "Reading page text...",
        "Extracting useful context...",
        "Preparing URL context...",
    ]


@pytest.mark.asyncio
async def test_get_url_context_progress_sequence_streams_each_phase() -> None:
    tool = get_url_context.get()
    emitter = DeclarativeProgressEmitter(tool.progress_updates, interval_seconds=0.01, randomize=False)

    emitter.start()
    try:
        emitted = [await asyncio.wait_for(emitter.queue.get(), timeout=1) for _ in range(len(tool.progress_updates))]
    finally:
        await emitter.stop()

    assert [(payload.phase, payload.status) for payload in emitted] == [
        (phrase.phase, phrase.status) for phrase in tool.progress_updates
    ]
