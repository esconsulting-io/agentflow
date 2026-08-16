from __future__ import annotations

import pytest

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources import url as url_source_module
from framework.knowledge.sources.url import UrlKnowledgeSource
from framework.knowledge.sources.url_safety import UnsafeUrlError

pytestmark = pytest.mark.unit


class _Session:
    pass


def _source() -> UrlKnowledgeSource:
    return UrlKnowledgeSource(
        ["https://example.test"],
        chunking_config=get_document_type_config("url"),
    )


@pytest.mark.asyncio
async def test_url_source_propagates_unsafe_fetch_redirect(monkeypatch) -> None:
    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr(url_source_module, "fetch_text_with_safe_redirects", _raise_unsafe_redirect)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await _source()._fetch_url_content(_Session(), "https://example.test")


@pytest.mark.asyncio
async def test_url_source_load_propagates_unsafe_fetch_redirect(monkeypatch) -> None:
    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr(url_source_module, "fetch_text_with_safe_redirects", _raise_unsafe_redirect)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        async for _doc in _source().load():
            pass
