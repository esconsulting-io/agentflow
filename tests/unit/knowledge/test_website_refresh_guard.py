from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from framework.knowledge.website_refresh_guard import raise_if_any_website_requires_refresh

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


def test_multiple_refresh_only_websites_use_compact_refresh_message() -> None:
    with pytest.raises(HTTPException) as exc:
        raise_if_any_website_requires_refresh(
            [
                _website_kb("Docs", needs_refresh=True),
                _website_kb("Pricing", needs_refresh=True),
            ]
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Website knowledge base(s) must be refreshed before search: 'Docs', 'Pricing'"


def test_mixed_website_block_reasons_preserve_specific_processing_reason() -> None:
    with pytest.raises(HTTPException) as exc:
        raise_if_any_website_requires_refresh(
            [
                _website_kb("Queued", processing_status="queued", needs_refresh=True),
                _website_kb("Stale", needs_refresh=True),
            ]
        )

    detail = exc.value.detail
    assert exc.value.status_code == 409
    assert "Website knowledge base 'Queued' is still processing" in detail
    assert "Website knowledge base 'Stale' must be refreshed before search" in detail
