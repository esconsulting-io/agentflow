from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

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
from tests.fixtures.knowledge_base_detail import knowledge_base_detail_fixture
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def processing_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    async def renew(_kb_id: str) -> bool:
        return True

    async def publish(*_args, **_kwargs) -> bool:
        return True

    monkeypatch.setattr(create_from_url_module, "start_provisional_website_ingestion", renew)
    monkeypatch.setattr(create_from_url_module, "touch_website_processing_heartbeat", renew)
    monkeypatch.setattr(create_from_url_module, "publish_provisional_website_ingestion", publish)


@pytest.fixture
def client() -> TestClient:
    async def _current_user() -> AuthenticatedPrincipal:
        set_current_tenant("test")
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"),
            email="test@example.com",
            tenant_name="test",
            token_scopes=("agentflow:admin",),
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
        "/api/v1/knowledge-bases/from-url",
        data={
            "name": "private-url",
            "description": "should be rejected before KB config validation",
            "website_url": "http://169.254.169.254/latest/meta-data",
        },
    )

    assert response.status_code == 400
    assert "non-public" in response.text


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
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000002"
        name = "background-unsafe-redirect"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(self) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            raise UnsafeUrlError("URL host resolves to a non-public address")

    async def _delete_kb_resources_by_identity(*, kb_id: str, kb_name: str, include_legacy_uploads: bool) -> None:
        assert include_legacy_uploads is False
        deleted_kb_ids.append((kb_id, kb_name))

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(
        create_from_url_module,
        "delete_kb_resources_by_identity",
        _delete_kb_resources_by_identity,
    )

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert deleted_kb_ids == [("00000000-0000-0000-0000-000000000002", "background-unsafe-redirect")]


@pytest.mark.asyncio
async def test_background_url_cleanup_failure_is_left_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000008"
        name = "cleanup-retry"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            assert is_active is False

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            raise WebsiteIngestionError("no searchable website content")

    async def _fail_cleanup(**_kwargs) -> None:
        raise RuntimeError("cleanup unavailable")

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "delete_kb_resources_by_identity", _fail_cleanup)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["processing_status"] == "cleanup_pending"
    assert kb.source_config["website"]["needs_refresh"] is True


@pytest.mark.asyncio
async def test_background_empty_website_removes_provisional_kb_and_skips_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    deleted: list[str] = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000006"
        name = "title-only-site"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(self) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            raise WebsiteIngestionError("no website HTML content found")

    async def _register_kb_in_registry(_kb) -> None:
        calls.append("register")

    async def _delete_kb_resources_by_identity(*, kb_id: str, **_kwargs) -> None:
        deleted.append(kb_id)

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(
        create_from_url_module,
        "delete_kb_resources_by_identity",
        _delete_kb_resources_by_identity,
    )

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert deleted == ["00000000-0000-0000-0000-000000000006"]
    assert calls == []


@pytest.mark.asyncio
async def test_background_zero_chunk_ingestion_is_not_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000007"
        name = "empty-index"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            if is_active is True:
                calls.append("publish")

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            return None

        async def build_or_load(
            self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False, creation_ownership=None
        ) -> set[str]:
            assert force_rebuild is True
            return set()

    async def _delete_kb_resources_by_identity(*, kb_id: str, kb_name: str, include_legacy_uploads: bool) -> None:
        assert kb_id == _FakeKb.id
        assert kb_name == _FakeKb.name
        assert include_legacy_uploads is False
        calls.append("delete")

    async def _register_kb_in_registry(_kb) -> None:
        calls.append("register")

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(
        create_from_url_module,
        "delete_kb_resources_by_identity",
        _delete_kb_resources_by_identity,
    )
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)

    await create_from_url_module._process_url_kb_in_background(_FakeKb(), "test")

    assert calls == ["delete"]


@pytest.mark.asyncio
async def test_processing_heartbeat_cancels_work_after_lease_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_cancelled = asyncio.Event()

    async def work() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            work_cancelled.set()

    async def lease_lost(_kb_id: str) -> bool:
        return False

    monkeypatch.setattr(create_from_url_module, "_WEBSITE_PROCESSING_HEARTBEAT_SECONDS", 0.0)
    monkeypatch.setattr(create_from_url_module, "touch_website_processing_heartbeat", lease_lost)

    with pytest.raises(RuntimeError, match="processing lease was lost"):
        await create_from_url_module._run_with_website_processing_heartbeat(work(), "kb-1")

    assert work_cancelled.is_set()


@pytest.mark.asyncio
async def test_processing_heartbeat_treats_storage_error_as_unknown_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unavailable(_kb_id: str) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(create_from_url_module, "touch_website_processing_heartbeat", unavailable)

    with pytest.raises(
        create_from_url_module._WebsiteIngestionLeaseLostError,
        match="could not be verified",
    ):
        await create_from_url_module._require_website_processing_lease("kb-1")


@pytest.mark.asyncio
async def test_background_lease_loss_defers_cleanup_to_the_reaper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000009"
        name = "lease-lost"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            return None

    async def lose_lease(_awaitable, _kb_id: str):  # noqa: ANN001, ANN202
        _awaitable.close()
        raise create_from_url_module._WebsiteIngestionLeaseLostError("lost")

    deleted: list[str] = []

    async def delete(*, kb_id: str, **_kwargs) -> None:
        deleted.append(kb_id)

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "_run_with_website_processing_heartbeat", lose_lease)
    monkeypatch.setattr(create_from_url_module, "delete_kb_resources_by_identity", delete)

    await create_from_url_module._process_url_kb_in_background(_FakeKb(), "test")

    assert deleted == []


@pytest.mark.asyncio
async def test_background_url_post_processing_failure_keeps_ready_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publication_calls: list[tuple[str, str, str]] = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000003"
        name = "post-processing-failure"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            return None

        async def build_or_load(
            self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False, creation_ownership=None
        ) -> set[str]:
            assert force_rebuild is True
            return {"document-1"}

    async def _register_kb_in_registry(_kb) -> None:
        raise RuntimeError("registry unavailable")

    async def publish(kb_id: str, *, expected_status: str, required_protocol: str) -> bool:
        publication_calls.append((kb_id, expected_status, required_protocol))
        return True

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(create_from_url_module, "publish_provisional_website_ingestion", publish)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["processing_status"] == "ready"
    assert "processing_error" not in kb.source_config["website"]
    assert publication_calls == [
        (
            _FakeKb.id,
            "processing",
            kb_persistence_module.WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
        )
    ]


@pytest.mark.asyncio
async def test_background_url_publication_fence_skips_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000004"
        name = "publication-fenced"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            return None

        async def build_or_load(
            self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False, creation_ownership=None
        ) -> set[str]:
            assert force_rebuild is True
            return {"document-1"}

    async def _register_kb_in_registry(_kb) -> None:
        calls.append("register")

    async def publication_fenced(*_args, **_kwargs) -> bool:
        return False

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _register_kb_in_registry)
    monkeypatch.setattr(create_from_url_module, "publish_provisional_website_ingestion", publication_fenced)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["processing_status"] == "processing"
    assert calls == []


@pytest.mark.asyncio
async def test_background_url_publication_error_is_left_for_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class _FakeKb:
        source_type = "website"
        id = "00000000-0000-0000-0000-000000000005"
        name = "publication-deferred"
        source_config = {"processing_status": "queued", "website": {}}

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            return None

        async def build_or_load(
            self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False, creation_ownership=None
        ) -> set[str]:
            assert force_rebuild is True
            return {"document-1"}

    async def publication_error(*_args, **_kwargs) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("framework.database.connection.tenant_context", lambda _tenant: _TenantContext())
    monkeypatch.setattr(create_from_url_module, "publish_provisional_website_ingestion", publication_error)

    kb = _FakeKb()
    await create_from_url_module._process_url_kb_in_background(kb, "test")

    assert kb.source_config["processing_status"] == "processing"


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

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            return None

        async def build_or_load(
            self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False, creation_ownership=None
        ) -> set[str]:
            assert force_rebuild is True
            return {"document-1"}

        def to_dict(self) -> dict[str, object]:
            return {"name": self.name, "source_type": "website"}

    async def _allow_url(url: str) -> str:
        return url.rstrip("/")

    async def _validate_config(**kwargs) -> None:
        validation_order.append("config")
        captured["validated"] = kwargs

    async def _validate_embedding_model(model, tenant_id) -> None:
        validation_order.append("embedding")
        captured["embedding_validation"] = (model, tenant_id)

    def _create_kb_instance(**kwargs):
        captured["created"] = kwargs
        return _FakeKb()

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _validate_config)
    monkeypatch.setattr(create_from_url_module, "validate_kb_embedding_model", _validate_embedding_model)
    monkeypatch.setattr(create_from_url_module, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_url_module, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(
        create_from_url_module,
        "authorized_knowledge_base_detail",
        AsyncMock(side_effect=lambda kb, _request, _user: knowledge_base_detail_fixture(kb.id)),
    )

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
    payload = response.json()
    assert payload["id"] == "11111111-1111-1111-1111-111111111111"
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
            "provisional_publication_protocol": kb_persistence_module.WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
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

    response = client.post("/api/v1/knowledge-bases/from-url", data=payload)

    assert response.status_code == 400
    assert expected_detail in response.text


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

        async def save_to_database(
            self, *, is_active: bool | None = None, creation_ownership=None, processing_status=None
        ) -> None:
            return None

        async def initialize(self, *, load_source: bool = True) -> None:
            assert load_source is False
            return None

        async def build_or_load(
            self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False, creation_ownership=None
        ) -> set[str]:
            assert force_rebuild is True
            return {"document-1"}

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
    monkeypatch.setattr(
        create_from_url_module,
        "authorized_knowledge_base_detail",
        AsyncMock(side_effect=lambda kb, _request, _user: knowledge_base_detail_fixture(kb.id)),
    )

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
    monkeypatch.setattr("app.endpoints.knowledge_bases.preview.WebsiteKnowledgeSource", _FakeWebsiteSource)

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
    monkeypatch.setattr("app.endpoints.knowledge_bases.preview.WebsiteKnowledgeSource", _FailingWebsiteSource)

    response = client.post(
        "/api/v1/knowledge-bases/website-preview",
        data={"website_url": "https://docs.example.test/"},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "no website HTML content found"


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
