"""Exact structured output and tenant-admin API boundary contracts."""

from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest

from app.endpoints import conversation_topics as endpoint
from app.middleware.auth0_middleware import get_current_user
from framework.conversation_topics.models import Classification, Topic, TopicSettings, classification_format


def _tenant_admin():
    return SimpleNamespace(principal_kind="human", token_scopes=("agentflow:admin",))


def catalog():
    return [
        Topic(id="other", name="Other", description="No available topic fits.", source="system"),
        Topic(id="support", name="Support", description="Product support questions.", source="admin"),
    ]


@pytest.mark.parametrize(
    "value",
    [
        {"existing_topic_ids": [], "new_topic": None},
        {"existing_topic_ids": ["support", "support"], "new_topic": None},
        {"existing_topic_ids": ["other", "support"], "new_topic": None},
        {"existing_topic_ids": ["support"], "new_topic": None, "unexpected": True},
        {"existing_topic_ids": ["support"]},
        {"existing_topic_ids": [], "new_topic": {"name": "Other", "description": "Uncategorized"}},
    ],
)
def test_invalid_result_cannot_reach_persistence(value):
    with pytest.raises(ValidationError):
        Classification.model_validate(value)


def test_schema_contains_exact_catalog_and_enforces_creation_policy():
    schema = classification_format(catalog(), TopicSettings())["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    selection = schema["schema"]["properties"]["existing_topic_ids"]
    assert selection["items"]["enum"] == ["support"]
    assert "support: Support — Product support questions." in selection["description"]
    result = Classification(existing_topic_ids=["other"], new_topic=None)
    with pytest.raises(ValueError, match="Create a topic"):
        result.validate_catalog(catalog(), TopicSettings())
    full = TopicSettings(max_topics=2)
    result.validate_catalog(catalog(), full)
    full_props = classification_format(catalog(), full)["json_schema"]["schema"]["properties"]
    assert full_props["existing_topic_ids"]["items"]["enum"] == ["other", "support"]
    assert classification_format(catalog(), TopicSettings(allow_creation=False))["json_schema"]["schema"]["properties"][
        "new_topic"
    ] == {"type": "null"}
    with pytest.raises(ValueError, match="unavailable"):
        Classification(existing_topic_ids=["unknown"], new_topic=None).validate_catalog(catalog(), TopicSettings())


async def test_api_rejects_unauthenticated_reads_and_invalid_settings_without_writing(monkeypatch):
    from unittest.mock import AsyncMock

    from app.middleware import auth0_middleware

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)

    app = FastAPI()
    app.include_router(endpoint.router)
    save = AsyncMock()
    monkeypatch.setattr(endpoint.store, "save_settings", save)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/conversation-topics")).status_code == 401
        app.dependency_overrides[get_current_user] = _tenant_admin
        response = await client.put("/conversation-topics/settings", json={"enabled": "true", "max_topics": 0})
        assert response.status_code == 422
        save.assert_not_awaited()


@pytest.mark.parametrize("color", ["red", "#fff", "#12345678", "url(https://example.test)", None])
def test_topic_color_rejects_non_hex_display_values(color):
    from pydantic import ValidationError

    from framework.conversation_topics.models import TopicWrite

    with pytest.raises(ValidationError):
        TopicWrite(name="Support", description="Product help", color=color)


@pytest.mark.parametrize(
    "start,end", [("bad", "2026-02-01"), ("2026-02-01", "2026-02-01"), ("2025-01-01", "2026-02-01")]
)
async def test_analytics_rejects_invalid_ranges_before_query(monkeypatch, start, end):
    from unittest.mock import AsyncMock

    app = FastAPI()
    app.include_router(endpoint.router)
    app.dependency_overrides[get_current_user] = _tenant_admin
    query = AsyncMock()
    monkeypatch.setattr(endpoint, "analytics", query)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/conversation-topics/analytics", params={"start": start, "end": end})
    assert response.status_code == 422
    query.assert_not_awaited()
