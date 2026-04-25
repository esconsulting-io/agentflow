from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import update as update_endpoint
from framework.middleware.auth0_middleware import Auth0User


def _auth_user(tenant_name: str) -> Auth0User:
    return Auth0User(auth0_user_id="auth0|test", email="test@example.com", tenant_name=tenant_name)


class _FakeUpdateKB:
    def __init__(self) -> None:
        self.name = "Website KB"
        self.source_config = {"website": {}}
        self.source_type = "website"
        self.source_paths = ["https://example.com"]
        self.updated_at = None
        self._tenant = "syncly"
        self.saved = False

    async def save_to_database(self) -> None:
        self.saved = True

    def to_dict(self) -> dict[str, object]:
        return {"source_config": self.source_config}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        ({"max_crawl_depth": -1}, "max_crawl_depth must be at least 0"),
        ({"max_crawl_pages": 0}, "max_crawl_pages must be at least 1"),
        ({"crawl_delay": -0.1}, "crawl_delay must be at least 0"),
    ],
)
async def test_website_update_rejects_invalid_crawl_bounds(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    detail: str,
) -> None:
    kb = _FakeUpdateKB()

    async def fake_get_kb_from_database(_id: str) -> _FakeUpdateKB:
        return kb

    monkeypatch.setattr(update_endpoint, "get_kb_from_database", fake_get_kb_from_database)

    with pytest.raises(HTTPException) as exc_info:
        await update_endpoint.update_knowledge_base(payload, id="kb-id", current_user=_auth_user("syncly"))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == detail
    assert kb.saved is False


@pytest.mark.asyncio
async def test_website_update_persists_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB()

    async def fake_get_kb_from_database(_id: str) -> _FakeUpdateKB:
        return kb

    async def allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(update_endpoint, "get_kb_from_database", fake_get_kb_from_database)
    monkeypatch.setattr(update_endpoint, "assert_url_fetch_allowed", allow_url)
    monkeypatch.setattr(update_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await update_endpoint.update_knowledge_base(
        {
            "website_url": "https://example.com/docs",
            "max_crawl_depth": "2",
            "max_crawl_pages": 12.0,
            "crawl_delay": 0,
            "include_patterns": ["/docs"],
            "exclude_patterns": ["/admin"],
        },
        id="kb-id",
        current_user=_auth_user("syncly"),
    )

    assert kb.saved is True
    assert kb.source_type == "website"
    assert kb.source_paths == ["https://example.com/docs"]
    assert kb.source_config["website"] == {
        "max_crawl_depth": 2,
        "max_crawl_pages": 12,
        "crawl_delay": 0.0,
        "include_patterns": ["/docs"],
        "exclude_patterns": ["/admin"],
        "needs_refresh": True,
    }
    assert response["requires_refresh"] is True
    assert response["updated_fields"] == [
        "website_url",
        "max_crawl_depth",
        "max_crawl_pages",
        "crawl_delay",
        "include_patterns",
        "exclude_patterns",
    ]


@pytest.mark.asyncio
async def test_website_update_rejects_fractional_integer_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB()

    async def fake_get_kb_from_database(_id: str) -> _FakeUpdateKB:
        return kb

    monkeypatch.setattr(update_endpoint, "get_kb_from_database", fake_get_kb_from_database)

    with pytest.raises(HTTPException) as exc_info:
        await update_endpoint.update_knowledge_base(
            {"max_crawl_pages": 1.5},
            id="kb-id",
            current_user=_auth_user("syncly"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "max_crawl_pages must be an integer"
    assert kb.saved is False
