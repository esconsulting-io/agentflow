from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints.knowledge_bases import (
    create_from_url as create_from_url_module,
    preview as preview_module,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.sources.website import WebsiteIngestionError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@pytest.fixture
def client(app_dependency_overrides) -> TestClient:
    async def _current_user() -> AuthenticatedPrincipal:
        set_current_tenant("test")
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"),
            email="test@example.com",
            tenant_name="test",
            token_scopes=("agentflow:admin",),
        )

    app_dependency_overrides[get_current_user] = _current_user
    try:
        yield TestClient(app)
    finally:
        set_current_tenant(None)


@pytest.mark.protected_behavior("security-0239")
def test_create_from_url_rejects_private_network_targets_before_database(client: TestClient) -> None:
    response = client.post(
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": "private-url",
            "description": "should be rejected before KB config validation",
            "website_url": "http://169.254.169.254/latest/meta-data",
        },
    )

    assert response.status_code == 400
    assert "non-public" in response.text


@pytest.mark.protected_behavior("security-0235")
def test_all_kb_metadata_request_boundaries_reject_reserved_ownership_keys(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", allow_url)
    monkeypatch.setattr(preview_module, "assert_url_fetch_allowed", allow_url)
    forged = '{"ownership_quarantine":{"manifest_digest":"forged"}}'
    requests = (
        (
            "/api/v1/knowledge-bases",
            {"name": "forged-file", "kb_metadata": forged},
            {"files": ("test.txt", b"content", "text/plain")},
        ),
        (
            "/api/v1/knowledge-bases/from-url",
            {"name": "forged-url", "website_url": "https://example.com", "kb_metadata": forged},
            None,
        ),
        (
            "/api/v1/knowledge-bases/preview",
            {"kb_metadata": forged},
            {"files": ("test.txt", b"content", "text/plain")},
        ),
        (
            "/api/v1/knowledge-bases/website-preview",
            {"website_url": "https://example.com", "kb_metadata": forged},
            None,
        ),
    )

    for path, data, files in requests:
        response = client.post(path, data=data, files=files)
        assert response.status_code == 400, (path, response.text)
        assert "reserved ownership" in response.text


@pytest.mark.protected_behavior("security-0237")
def test_create_from_url_persists_crawl_config_and_overlap(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    validation_order: list[str] = []

    class _FakeKb:
        source_type = "website"
        id = "11111111-1111-1111-1111-111111111111"
        name = "docs-kb"
        source_config: dict[str, object] = {}

        async def save_to_database(self, *, published: bool = True, processing_status=None) -> None:
            return None

    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    async def _validate_config(**kwargs) -> None:
        validation_order.append("config")
        captured["validated"] = kwargs

    async def _validate_embedding_model(model, tenant_id) -> str:
        validation_order.append("embedding")
        captured["embedding_validation"] = (model, tenant_id)
        return model or "openai/text-embedding-3-small"

    def _create_kb_instance(**kwargs):
        captured["created"] = kwargs
        return _FakeKb()

    async def _submit(**kwargs) -> str:
        captured["submitted"] = kwargs
        return "job-1"

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _validate_config)
    monkeypatch.setattr(create_from_url_module, "resolve_kb_embedding_model", _validate_embedding_model)
    monkeypatch.setattr(create_from_url_module, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_url_module, "submit_website_creation_job", _submit)

    response = client.post(
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": "docs-kb",
            "description": "Documentation KB",
            "website_url": "https://docs.example.test/",
            "chunk_size": "1200",
            "chunk_overlap": "300",
            "vector_db_type": "pgvector",
            "include_patterns": '["docs"]',
            "exclude_patterns": '["archive"]',
            "max_crawl_depth": "2",
            "max_crawl_pages": "100",
            "crawl_delay": "0.5",
            "embedding_model": "openai/text-embedding-3-large",
        },
    )

    assert response.status_code == 202, response.text
    assert response.json() == {"knowledge_base_id": "11111111-1111-1111-1111-111111111111", "job_id": "job-1"}
    assert captured["embedding_validation"] == (
        "openai/text-embedding-3-large",
        "test",
    )
    assert validation_order == ["config", "embedding"]
    assert captured["created"]["embedding_model"] == "openai/text-embedding-3-large"

    validated = captured["validated"]
    assert isinstance(validated, dict)
    assert validated["overlap_percentage"] == 0.25

    created = captured["created"]
    assert isinstance(created, dict)
    assert created["source_paths"] == ["https://docs.example.test"]
    assert created["overlap_percentage"] == 0.25
    assert created["source_config"] == {
        "website": {
            "max_crawl_depth": 2,
            "max_crawl_pages": 100,
            "crawl_delay": 0.5,
            "exclude_patterns": ["archive"],
            "include_patterns": ["docs"],
        }
    }
    assert created["owner_scope"] is None


@pytest.mark.protected_behavior("security-0240")
@pytest.mark.parametrize(
    ("field", "value", "expected_detail"),
    [
        ("max_crawl_depth", "-1", "max_crawl_depth must be between 0 and 10"),
        ("max_crawl_depth", "11", "max_crawl_depth must be between 0 and 10"),
        ("max_crawl_pages", "0", "max_crawl_pages must be between 1 and 100"),
        ("max_crawl_pages", "101", "max_crawl_pages must be between 1 and 100"),
        ("crawl_delay", "-0.1", "crawl_delay must be between 0 and 10 seconds"),
        ("crawl_delay", "10.5", "crawl_delay must be between 0 and 10 seconds"),
    ],
)
def test_create_from_url_validates_crawl_bounds(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
    expected_detail: str,
) -> None:
    async def _allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    payload = {
        "name": "docs-kb",
        "website_url": "https://docs.example.test/",
        field: value,
    }

    response = client.post("/api/v1/knowledge-bases/from-url", data=payload)

    assert response.status_code == 400
    assert expected_detail in response.text


@pytest.mark.protected_behavior("security-0236")
def test_create_from_url_allows_single_page_no_delay_crawl(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _FakeKb:
        source_type = "website"
        id = "22222222-2222-2222-2222-222222222222"
        name = "single-page-kb"
        source_config: dict[str, object] = {}

        async def save_to_database(self, *, published: bool = True, processing_status=None) -> None:
            return None

    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    async def _validate_config(**_kwargs) -> None:
        return None

    def _create_kb_instance(**kwargs):
        captured["created"] = kwargs
        return _FakeKb()

    async def _submit(**kwargs) -> str:
        captured["submitted"] = kwargs
        return "job-1"

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _validate_config)
    monkeypatch.setattr(
        create_from_url_module, "resolve_kb_embedding_model", AsyncMock(return_value="openai/text-embedding-3-small")
    )
    monkeypatch.setattr(create_from_url_module, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_url_module, "submit_website_creation_job", _submit)

    response = client.post(
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": "single-page-kb",
            "website_url": "https://docs.example.test/",
            "max_crawl_depth": "0",
            "crawl_delay": "0",
        },
    )

    assert response.status_code == 202, response.text
    created = captured["created"]
    assert isinstance(created, dict)
    assert created["source_config"]["website"]["max_crawl_depth"] == 0
    assert created["source_config"]["website"]["crawl_delay"] == 0.0


@pytest.mark.protected_behavior("security-0238")
def test_create_from_url_rejects_non_string_pattern_items(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)

    response = client.post(
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": "docs-kb",
            "website_url": "https://docs.example.test/",
            "include_patterns": '["docs", 123]',
        },
    )

    assert response.status_code == 400
    assert "include_patterns must only contain strings" in response.text


@pytest.mark.protected_behavior("security-0243")
def test_website_preview_uses_crawler_source_and_shared_pattern_validation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    class _FakeWebsiteSource:
        crawl_errors: list[dict[str, object]] = []

        def __init__(self, **kwargs) -> None:
            captured["source_kwargs"] = kwargs

        async def load(self):
            yield Document(
                id="doc-1",
                content="Pricing content for preview.",
                metadata={
                    "url": "https://docs.example.test/pricing",
                    "title": "Pricing",
                    "keywords": ["plans", "billing"],
                    "token_count": 5,
                    "character_count": 28,
                    "total_chunks": 1,
                },
                chunk_index=0,
            )

    monkeypatch.setattr(preview_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.knowledge_bases.preview.WebsiteKnowledgeSource", _FakeWebsiteSource
    )

    response = client.post(
        "/api/v1/knowledge-bases/website-preview",
        data={
            "website_url": "https://docs.example.test/",
            "chunk_size": "1200",
            "overlap_percentage": "0.125",
            "chunking_strategy": "html",
            "include_patterns": '["docs", "pricing"]',
            "exclude_patterns": '["archive"]',
            "max_crawl_depth": "10",
            "max_crawl_pages": "100",
            "crawl_delay": "0.5",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["preview"]["metrics"]["total_files_sampled"] == 1
    assert body["preview"]["files"][0]["original_name"] == "Pricing"
    assert body["preview"]["files"][0]["chunks"][0]["content_preview"] == "Pricing content for preview."

    source_kwargs = captured["source_kwargs"]
    assert isinstance(source_kwargs, dict)
    assert source_kwargs["url"] == "https://docs.example.test"
    assert source_kwargs["max_depth"] == 2
    assert source_kwargs["max_pages"] == 5
    # Interactive previews bound the robots.txt Crawl-delay contribution to the
    # preview pacing cap; real crawls keep the crawler's 10s max.
    assert source_kwargs["max_robots_crawl_delay"] == 1.0
    assert source_kwargs["include_patterns"] == ["docs", "pricing"]
    assert source_kwargs["exclude_patterns"] == ["archive"]
    assert body["suggestions"]["llm_enrichment_recommended"] is True


@pytest.mark.protected_behavior("security-0241")
def test_website_preview_maps_terminal_ingestion_failure_to_502(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    class _FailingWebsiteSource:
        crawl_errors: list[dict[str, object]] = []

        def __init__(self, **_kwargs) -> None:
            pass

        async def load(self):
            raise WebsiteIngestionError("no website HTML content found")
            yield  # pragma: no cover

    monkeypatch.setattr(preview_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.knowledge_bases.preview.WebsiteKnowledgeSource", _FailingWebsiteSource
    )

    response = client.post(
        "/api/v1/knowledge-bases/website-preview",
        data={"website_url": "https://docs.example.test/"},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "The website could not be crawled. Its robots.txt may disallow crawling or be unreachable, "
        "or the site returned no readable HTML pages."
    )


@pytest.mark.protected_behavior("security-0242")
def test_website_preview_rejects_invalid_raw_crawl_controls(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    monkeypatch.setattr(preview_module, "assert_url_fetch_allowed", _allow_url)

    response = client.post(
        "/api/v1/knowledge-bases/website-preview",
        data={
            "website_url": "https://docs.example.test/",
            "max_crawl_depth": "10",
            "max_crawl_pages": "100",
            "crawl_delay": "-0.1",
        },
    )

    assert response.status_code == 400
    assert "crawl_delay must be between 0 and 10 seconds" in response.text


@pytest.mark.parametrize("kind", ["files", "website"])
def test_opt_in_settings_meter_one_request_for_excerpts_only(client, monkeypatch, kind):
    import json
    from types import SimpleNamespace

    from agentflow_core.app.endpoints.knowledge_bases import settings_suggestions as drafting

    settings = {
        "name": "Solar guide",
        "description": "Solar panel installation",
        "group": "Energy",
        "tags": ["solar"],
        "icon": "book",
        "icon_color": "green",
        "chunking_strategy": "recursive",
        "chunk_size": 1200,
        "overlap_percent": 15,
    }
    completion = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(settings)))]
        )
    )
    monkeypatch.setattr(
        drafting, "resolve_tenant_model", AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o-mini"))
    )
    monkeypatch.setattr(
        drafting, "ServiceRegistry", SimpleNamespace(get=lambda *_: SimpleNamespace(create_chat_completion=completion))
    )

    class Source:
        crawl_errors = []

        def __init__(self, **kwargs):
            pass

        async def load(self):
            yield Document(
                id="doc",
                content="Solar installation",
                metadata={"url": "https://private.example.test"},
                chunk_index=0,
            )

    if kind == "files":
        monkeypatch.setattr(preview_module, "FileKnowledgeSource", Source)

        def request(enabled):
            return client.post(
                "/api/v1/knowledge-bases/preview",
                files={"files": ("private.md", b"Solar installation")},
                data={"suggest_settings": "true"} if enabled else {},
            )
    else:
        monkeypatch.setattr(
            preview_module, "assert_url_fetch_allowed", AsyncMock(return_value="https://private.example.test")
        )

        monkeypatch.setattr(preview_module, "WebsiteKnowledgeSource", Source)

        def request(enabled):
            return client.post(
                "/api/v1/knowledge-bases/website-preview",
                data={
                    "website_url": "https://private.example.test",
                    **({"suggest_settings": "true"} if enabled else {}),
                },
            )

    normal = request(False)
    assert normal.status_code == 200, normal.text
    completion.assert_not_awaited()
    response = request(True)
    assert response.status_code == 200, response.text
    assert response.json()["suggestions"]["settings"] == settings
    completion.assert_awaited_once()
    call = completion.await_args.kwargs
    assert call["tenant_id"] == "test"
    assert call["usage_event_key"].startswith(f"kb_settings:{kind}:")
    assert "Solar installation" in call["messages"][1]["content"]
    assert "private" not in call["messages"][1]["content"]
    settings["visibility"] = "public"
    completion.return_value.choices[0].message.content = json.dumps(settings)
    assert request(True).status_code == 502
