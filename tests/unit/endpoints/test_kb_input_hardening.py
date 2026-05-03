from __future__ import annotations

from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import processors

pytestmark = [pytest.mark.unit]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["../escape", "folder/name", "folder\\name", ".", "..", "bad\x00name"])
async def test_validate_kb_config_rejects_path_like_names(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_existing(_name: str):
        return None

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_kb_by_name_from_database", _no_existing)

    with pytest.raises(HTTPException) as exc_info:
        await processors.validate_kb_config(
            name=name,
            description="",
            chunk_size=1000,
            overlap_percentage=0.1,
            vector_db_type="pgvector",
        )

    assert exc_info.value.status_code == 400
    assert "path" in exc_info.value.detail


@pytest.mark.parametrize(
    "depth,pages,delay",
    [
        (processors.MAX_KB_CRAWL_DEPTH + 1, 1, 0.0),
        (1, processors.MAX_KB_CRAWL_PAGES + 1, 0.0),
        (1, 1, processors.MAX_KB_CRAWL_DELAY_SECONDS + 0.1),
    ],
)
def test_validate_website_crawl_config_rejects_unbounded_values(depth: int, pages: int, delay: float) -> None:
    with pytest.raises(HTTPException):
        processors.validate_website_crawl_config(depth, pages, delay)


def test_validate_website_crawl_config_accepts_bounds() -> None:
    processors.validate_website_crawl_config(
        processors.MAX_KB_CRAWL_DEPTH,
        processors.MAX_KB_CRAWL_PAGES,
        processors.MAX_KB_CRAWL_DELAY_SECONDS,
    )
