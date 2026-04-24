from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources.url_safety import UnsafeUrlError

pytestmark = pytest.mark.unit


class _Session:
    pass


def _load_url_source_module() -> ModuleType:
    module_path = Path("framework/knowledge/sources/url.py")
    spec = importlib.util.spec_from_file_location("_agentflow_url_source_under_test", module_path)
    assert spec is not None
    assert spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source(module: ModuleType) -> object:
    return module.UrlKnowledgeSource(
        ["https://example.test"],
        chunking_config=get_document_type_config("url"),
    )


@pytest.mark.asyncio
async def test_url_source_propagates_unsafe_fetch_redirect(monkeypatch) -> None:
    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    module = _load_url_source_module()
    monkeypatch.setattr(module, "fetch_text_with_safe_redirects", _raise_unsafe_redirect)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await _source(module)._fetch_url_content(_Session(), "https://example.test")


@pytest.mark.asyncio
async def test_url_source_load_propagates_unsafe_fetch_redirect(monkeypatch) -> None:
    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    module = _load_url_source_module()
    monkeypatch.setattr(module, "fetch_text_with_safe_redirects", _raise_unsafe_redirect)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        async for _doc in _source(module).load():
            pass
