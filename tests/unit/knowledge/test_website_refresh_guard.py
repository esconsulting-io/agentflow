from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from framework.knowledge.website_refresh_guard import (
    raise_if_any_website_search_blocked,
    website_requires_refresh,
)

pytestmark = pytest.mark.unit


def _website_kb(
    name: str,
    *,
    processing_status: str | None = None,
    needs_refresh: bool = False,
    processing_error: str | None = None,
) -> SimpleNamespace:
    website_config: dict[str, object] = {"needs_refresh": needs_refresh}
    if processing_status is not None:
        website_config["processing_status"] = processing_status
    if processing_error is not None:
        website_config["processing_error"] = processing_error
    return SimpleNamespace(name=name, source_type="website", source_config={"website": website_config})


def test_needs_refresh_is_an_admin_signal_not_a_search_block() -> None:
    docs = _website_kb("Docs", needs_refresh=True)

    assert website_requires_refresh(docs) is True
    raise_if_any_website_search_blocked([docs])


def test_website_block_reasons_preserve_specific_processing_reason() -> None:
    with pytest.raises(HTTPException) as exc:
        raise_if_any_website_search_blocked(
            [
                _website_kb("Queued", processing_status="queued", needs_refresh=True),
                _website_kb("Failed", processing_status="failed", processing_error="crawl timed out"),
            ]
        )

    detail = exc.value.detail
    assert exc.value.status_code == 409
    assert "Website knowledge base 'Queued' is still processing" in detail
    assert "Website knowledge base 'Failed' failed to process: crawl timed out" in detail
