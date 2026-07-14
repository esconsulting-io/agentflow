from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.asgi import app
from app.endpoints.knowledge_bases import create_from_url as create_from_url_module, preview as preview_module
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import set_current_tenant
from framework.knowledge import kb_persistence as kb_persistence_module
from framework.knowledge.base import Document
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.knowledge.sources.website import WebsiteIngestionError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.fixture
def client() -> TestClient:
    async def _current_user() -> AuthenticatedPrincipal:
        set_current_tenant("test")
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name="test"
        )

    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _current_user
    try:
        yield TestClient(app)
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous
        set_current_tenant(None)


def test_create_from_url_rejects_private_network_targets_before_database(client: TestClient) -> None:
    response = client.post(
        "/api/v1/knowledge-bases/create-from-url",
        data={
            "name": "private-url",
            "description": "should be rejected before KB config validation",
            "website_url": "http://169.254.169.254/latest/meta-data",
        },
    )

    assert response.status_code == 400
    assert "non-public" in response.text


@pytest.mark.asyncio
async def test_background_url_safety_failure_cleans_up_queued_kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted_kb_ids = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000002"
        name = "background-unsafe-redirect"
        source_config = {"website": {"processing_status": "queued"}}

        async def save_to_database(self) -> None:
            return None

        async def initialize(self) -> None:
            raise UnsafeUrlError("URL host resolves to a non-public address")

    async def _delete_failed_kb_record(kb_id: str, *, kb_name: str | None, tenant_name: str | None) -> None:
        deleted_kb_ids.append((kb_id, kb_name, tenant_name))

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "_delete_failed_kb_record", _delete_failed_kb_record)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert deleted_kb_ids == [("00000000-0000-0000-0000-000000000002", "background-unsafe-redirect", "test")]


@pytest.mark.asyncio
async def test_background_empty_website_marks_failed_and_skips_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000006"
        name = "title-only-site"
        source_config = {"website": {"processing_status": "queued"}}

        async def save_to_database(self) -> None:
            return None

        async def initialize(self) -> None:
            raise WebsiteIngestionError("JavaScript rendering is not configured")

    async def _register_kb_in_registry(_kb) -> None:
        calls.append("register")

    async def _assign_kb_to_main_agent(_kb_id: str) -> None:
        calls.append("assign")

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(create_from_url_module, "assign_kb_to_main_agent", _assign_kb_to_main_agent)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["website"] == {
        "processing_status": "failed",
        "processing_error": "JavaScript rendering is not configured",
        "needs_refresh": True,
    }
    assert calls == []


@pytest.mark.asyncio
async def test_background_url_post_processing_failure_keeps_completed_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000003"
        name = "post-processing-failure"
        source_config = {"website": {"processing_status": "queued"}}

        async def save_to_database(self) -> None:
            return None

        async def initialize(self) -> None:
            return None

    async def _register_kb_in_registry(_kb) -> None:
        return None

    async def _assign_kb_to_main_agent(_kb_id: str) -> None:
        raise RuntimeError("agent assignment unavailable")

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(create_from_url_module, "assign_kb_to_main_agent", _assign_kb_to_main_agent)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["website"]["processing_status"] == "completed"
    assert "processing_error" not in kb.source_config["website"]


@pytest.mark.asyncio
async def test_background_url_completed_status_failure_skips_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000004"
        name = "completed-status-failure"
        source_config = {"website": {"processing_status": "queued"}}

        async def save_to_database(self) -> None:
            if self.source_config["website"]["processing_status"] == "completed":
                raise RuntimeError("database unavailable")

        async def initialize(self) -> None:
            return None

    async def _register_kb_in_registry(_kb) -> None:
        calls.append("register")

    async def _assign_kb_to_main_agent(_kb_id: str) -> None:
        calls.append("assign")

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(create_from_url_module, "assign_kb_to_main_agent", _assign_kb_to_main_agent)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["website"]["processing_status"] == "processing"
    assert calls == []


@pytest.mark.asyncio
async def test_background_url_completed_status_retry_handles_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000005"
        name = "status-retry"
        source_config = {"website": {"processing_status": "queued"}}
        completed_save_attempts = 0

        async def save_to_database(self) -> None:
            if self.source_config["website"]["processing_status"] == "completed":
                self.completed_save_attempts += 1
                if self.completed_save_attempts == 1:
                    raise RuntimeError("transient database error")

        async def initialize(self) -> None:
            return None

    async def _register_kb_in_registry(_kb) -> None:
        return None

    async def _assign_kb_to_main_agent(_kb_id: str) -> None:
        return None

    async def _skip_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(create_from_url_module, "assign_kb_to_main_agent", _assign_kb_to_main_agent)
    monkeypatch.setattr(kb_persistence_module.asyncio, "sleep", _skip_sleep)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["website"]["processing_status"] == "completed"
    assert kb.completed_save_attempts == 2


def test_create_from_url_persists_crawl_config_and_overlap(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _FakeKb:
        id = "11111111-1111-1111-1111-111111111111"
        name = "docs-kb"
        source_config: dict[str, object] = {}

        async def save_to_database(self) -> None:
            return None

        def to_dict(self) -> dict[str, object]:
            return {"name": self.name, "source_type": "website"}

    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    async def _validate_config(**kwargs) -> None:
        captured["validated"] = kwargs

    def _create_kb_instance(**kwargs):
        captured["created"] = kwargs
        return _FakeKb()

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _validate_config)
    monkeypatch.setattr(create_from_url_module, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_url_module, "assign_kb_to_main_agent", _noop_async)

    response = client.post(
        "/api/v1/knowledge-bases/create-from-url",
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
        },
    )

    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["id"] == "11111111-1111-1111-1111-111111111111"
    assert payload["website_url"] == "https://docs.example.test"
    assert payload["status"] == "processing"
    assert payload["pages_crawled"] == 0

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

    response = client.post("/api/v1/knowledge-bases/create-from-url", data=payload)

    assert response.status_code == 400
    assert expected_detail in response.text


def test_create_from_url_allows_single_page_no_delay_crawl(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _FakeKb:
        id = "22222222-2222-2222-2222-222222222222"
        name = "single-page-kb"
        source_config: dict[str, object] = {}

        async def save_to_database(self) -> None:
            return None

        def to_dict(self) -> dict[str, object]:
            return {"name": self.name, "source_type": "website"}

    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    async def _validate_config(**_kwargs) -> None:
        return None

    def _create_kb_instance(**kwargs):
        captured["created"] = kwargs
        return _FakeKb()

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _validate_config)
    monkeypatch.setattr(create_from_url_module, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_url_module, "assign_kb_to_main_agent", _noop_async)

    response = client.post(
        "/api/v1/knowledge-bases/create-from-url",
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


def test_create_from_url_rejects_non_string_pattern_items(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)

    response = client.post(
        "/api/v1/knowledge-bases/create-from-url",
        data={
            "name": "docs-kb",
            "website_url": "https://docs.example.test/",
            "include_patterns": '["docs", 123]',
        },
    )

    assert response.status_code == 400
    assert "include_patterns must only contain strings" in response.text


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
    monkeypatch.setattr("framework.knowledge.sources.website.WebsiteKnowledgeSource", _FakeWebsiteSource)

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
    assert source_kwargs["include_patterns"] == ["docs", "pricing"]
    assert source_kwargs["exclude_patterns"] == ["archive"]
    assert body["suggestions"]["llm_enrichment_recommended"] is True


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
            raise WebsiteIngestionError("JavaScript rendering is not configured")
            yield  # pragma: no cover

    monkeypatch.setattr(preview_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.WebsiteKnowledgeSource", _FailingWebsiteSource)

    response = client.post(
        "/api/v1/knowledge-bases/website-preview",
        data={"website_url": "https://docs.example.test/"},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "JavaScript rendering is not configured"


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
