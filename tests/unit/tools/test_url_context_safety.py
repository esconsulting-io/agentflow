import pytest

from framework.exceptions import ToolError
from tools.research import url_context
from tools.research.url_context import get_url_context

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_get_url_context_blocks_localhost():
    result = await get_url_context(["http://localhost:8000/private"])

    assert "http://localhost:8000/private" in result
    # ``PublicNetworkResolver`` rejects loopback at TCP-resolve time and
    # ``assert_url_fetch_allowed`` rejects it at URL-validate time; either
    # surfaces the same ``UnsafeUrlError`` and lands as a ``URL refused``
    # entry in the dict.
    assert "URL refused" in result["http://localhost:8000/private"]


async def test_get_url_context_limits_url_count():
    with pytest.raises(ToolError):
        await get_url_context([f"https://example.com/{index}" for index in range(11)])


async def test_non_200_response_is_not_sent_to_trafilatura(monkeypatch):
    class Response:
        status = 302
        text = ""

    async def fake_fetch_text_with_safe_redirects(*_args, **_kwargs):
        return Response()

    def fail_extract(*_args, **_kwargs):
        raise AssertionError("non-200 responses should not be sent to Trafilatura")

    monkeypatch.setattr(url_context, "fetch_text_with_safe_redirects", fake_fetch_text_with_safe_redirects)
    monkeypatch.setattr(url_context.trafilatura, "extract", fail_extract)

    text, reason = await url_context._fetch_url_text_internal(
        "https://example.com/redirect", max_chars=url_context.MAX_CONTENT_LENGTH
    )

    assert text == ""
    assert reason == "HTTP 302"
