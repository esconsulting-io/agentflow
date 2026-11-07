"""PUT /knowledge-bases/{id} contract: request coercion, website settings, and
chunk_size (sent-as-null switches to auto sizing; omitted leaves the value unchanged)."""

from unittest.mock import AsyncMock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from starlette.requests import Request

from app.endpoints.knowledge_bases import list_get as list_get_endpoint, update as update_endpoint
from app.endpoints.knowledge_bases.update import UpdateKnowledgeBaseRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _auth_user(tenant_name: str = "syncly") -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name=tenant_name
    )


class _FakeUpdateKB:
    def __init__(self, source_type: str = "website") -> None:
        # `id` and `description` are surfaced in the endpoint's response dict
        # (`app/endpoints/knowledge_bases/update.py:268-275`); the fixture must
        # carry them or every successful update in this suite trips a 500 with
        # `AttributeError: ... has no attribute 'id'`.
        self.id = "kb-id"
        self.name = "Test KB"
        self.description = "Test knowledge base"
        self.source_type = source_type
        self.source_config: dict = {"website": {}} if source_type == "website" else {}
        self.source_paths = ["https://example.com"] if source_type == "website" else ["/uploads/doc.md"]
        self.chunk_size: int | None = 1000
        self.overlap_percentage = 0.15
        self.updated_at = None
        self._tenant = "syncly"
        self.saved = False
        self.reranker_model = None
        self._reranker = None

    async def save_to_database(self) -> None:
        self.saved = True

    def to_dict(self) -> dict[str, object]:
        return {
            "source_config": self.source_config,
            "chunk_size": self.chunk_size,
            "reranker_model": self.reranker_model,
        }


@pytest.mark.asyncio
async def test_reranker_enable_omission_disable_persist_without_rebuilding(monkeypatch):
    kb = _FakeUpdateKB(source_type="file")
    principal = _auth_user()
    resolve = AsyncMock()
    monkeypatch.setattr(update_endpoint, "resolve_tenant_model", resolve)
    enabled = await _run_update(
        monkeypatch,
        kb,
        UpdateKnowledgeBaseRequest(reranker_model="cohere/rerank-v4.0-fast"),
        current_user=principal,
    )
    assert enabled["configuration"]["reranker_model"] == "cohere/rerank-v4.0-fast"
    assert enabled["requires_reindex"] is False
    resolve.assert_awaited_once_with("syncly", "cohere/rerank-v4.0-fast", principal=principal, allow_fallback=False)
    omitted = await _run_update(
        monkeypatch, kb, UpdateKnowledgeBaseRequest(description="New description"), current_user=principal
    )
    assert omitted["configuration"]["reranker_model"] == "cohere/rerank-v4.0-fast"
    kb._reranker = object()
    disabled = await _run_update(
        monkeypatch, kb, UpdateKnowledgeBaseRequest(reranker_model=None), current_user=principal
    )
    assert disabled["configuration"]["reranker_model"] is None
    assert disabled["requires_reindex"] is False
    assert kb._reranker is None


@pytest.mark.asyncio
async def test_disabled_reranker_is_rejected_without_persisting_or_changing_model(monkeypatch):
    from framework.services.tenant_llm_service import TenantModelPolicyError

    kb = _FakeUpdateKB(source_type="file")
    monkeypatch.setattr(
        update_endpoint, "resolve_tenant_model", AsyncMock(side_effect=TenantModelPolicyError("model disabled"))
    )
    with pytest.raises(HTTPException) as rejected:
        await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest(reranker_model="cohere/rerank-v4.0-fast"))
    assert rejected.value.status_code == 422
    assert kb.saved is False
    assert kb.reranker_model is None


async def _run_update(
    monkeypatch: pytest.MonkeyPatch,
    kb: _FakeUpdateKB,
    body: UpdateKnowledgeBaseRequest,
    *,
    current_user: AuthenticatedPrincipal | None = None,
) -> dict:
    async def fake_get_authorized_kb_from_database(
        _id: str, _current_user, *, request: Request, write: bool = False, management: bool = False
    ) -> _FakeUpdateKB:
        assert request.url.path == "/api/v1/knowledge-bases/kb-id"
        assert write is True
        return kb

    async def allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(update_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(update_endpoint, "assert_url_fetch_allowed", allow_url)
    monkeypatch.setattr(update_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    request = Request({"type": "http", "method": "PUT", "path": "/api/v1/knowledge-bases/kb-id", "headers": []})
    return await update_endpoint.update_knowledge_base(
        request, body, id="kb-id", current_user=_auth_user() if current_user is None else current_user
    )


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"max_crawl_depth": -1}, "max_crawl_depth"),
        ({"max_crawl_pages": 0}, "max_crawl_pages"),
        ({"crawl_delay": -0.1}, "crawl_delay"),
        ({"max_crawl_pages": 1.5}, "max_crawl_pages"),
        ({"website_url": "   "}, "website_url"),
        ({"chunk_size": 10001}, "chunk_size"),
        ({"overlap_percentage": 1.0}, "overlap_percentage"),
        ({"image_text": {"version": "unknown"}}, "image_text"),
        ({"image_text": {"version": "pdf-region-v3", "max_pages": 64}}, "image_text"),
        ({"image_text": {"version": "pdf-region-v3", "max_regions": "64"}}, "image_text"),
        ({"image_text": {"version": "pdf-region-v4", "max_regions": 87}}, "image_text"),
    ],
)
def test_update_request_rejects_invalid_payload(payload: dict[str, object], field: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        UpdateKnowledgeBaseRequest(**payload)
    assert any(field in ".".join(str(loc) for loc in err["loc"]) for err in exc_info.value.errors())


def test_update_request_coerces_loose_inputs() -> None:
    body = UpdateKnowledgeBaseRequest(
        max_crawl_depth="2",
        max_crawl_pages=12.0,
        crawl_delay=0,
        include_patterns=["/docs", "  "],
        exclude_patterns=[" /admin "],
    )
    # Pydantic coerces the same loose shapes the old _coerce_int_at_least did.
    assert body.max_crawl_depth == 2
    assert body.max_crawl_pages == 12
    assert body.crawl_delay == 0.0
    # Pattern validators trim and drop empties, matching the old _coerce_pattern_list.
    assert body.include_patterns == ["/docs"]
    assert body.exclude_patterns == ["/admin"]


@pytest.mark.asyncio
async def test_website_update_persists_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB()
    body = UpdateKnowledgeBaseRequest(
        website_url="https://example.com/docs",
        max_crawl_depth="2",
        max_crawl_pages=12.0,
        crawl_delay=0,
        include_patterns=["/docs"],
        exclude_patterns=["/admin"],
    )

    response = await _run_update(monkeypatch, kb, body)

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
        "refresh_required_settings": [
            "crawl_delay",
            "exclude_patterns",
            "include_patterns",
            "max_crawl_depth",
            "max_crawl_pages",
            "website_url",
        ],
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
async def test_equivalent_website_root_url_does_not_require_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB()
    kb.source_paths = ["https://EXAMPLE.com/"]

    response = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest(website_url="https://example.com"))

    assert kb.source_paths == ["https://example.com"]
    assert "needs_refresh" not in kb.source_config["website"]
    assert response["requires_refresh"] is False


@pytest.mark.asyncio
async def test_pattern_lists_clear_when_sent_as_null(monkeypatch: pytest.MonkeyPatch) -> None:
    """``null`` and ``[]`` both clear pattern lists, matching the old
    ``_coerce_pattern_list(None) -> []`` semantic. Omitting the field
    leaves it untouched."""
    kb = _FakeUpdateKB()
    kb.source_config = {"website": {"include_patterns": ["/old"], "exclude_patterns": ["/old-bad"]}}

    await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest(include_patterns=None, exclude_patterns=[]))

    assert kb.source_config["website"]["include_patterns"] == []
    assert kb.source_config["website"]["exclude_patterns"] == []
    assert kb.source_config["website"]["needs_refresh"] is True


@pytest.mark.asyncio
async def test_indexing_refresh_settings_only_lists_changed_values(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB()

    await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest(chunk_size=1000, overlap_percentage=0.2))

    assert kb.source_config["website"]["refresh_required_settings"] == ["overlap_percentage"]


@pytest.mark.asyncio
async def test_chunk_size_sent_as_null_switches_to_auto_and_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB(source_type="file")

    response = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest.model_validate({"chunk_size": None}))

    assert kb.chunk_size is None
    assert kb.saved is True
    assert response["updated_fields"] == ["chunk_size"]
    assert response["requires_reindex"] is True
    assert response["configuration"]["chunk_size"] is None


@pytest.mark.asyncio
async def test_chunk_size_omitted_leaves_value_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB(source_type="file")

    response = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest.model_validate({"description": "renamed"}))

    assert kb.chunk_size == 1000
    assert response["updated_fields"] == ["description"]
    assert response["requires_reindex"] is False


@pytest.mark.asyncio
async def test_chunk_size_null_on_already_auto_kb_is_not_a_reindex(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeUpdateKB(source_type="file")
    kb.chunk_size = None

    response = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest.model_validate({"chunk_size": None}))

    assert kb.chunk_size is None
    assert response["updated_fields"] == ["chunk_size"]
    assert response["requires_reindex"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate",
    [
        {"version": "pdf-region-v3", "model": "openai/gpt-5.4-mini", "max_regions": 64},
        {"version": "pdf-region-v4", "model": "anthropic/claude-sonnet-4-6", "max_regions": 87},
        {
            "version": "pdf-region-v5",
            "model": "anthropic/claude-sonnet-4-6",
            "max_regions": 87,
            "representation": "pixel-repeat-detail-v1",
        },
    ],
)
async def test_image_policy_is_explicit_persisted_and_requires_reindex_only_when_changed(monkeypatch, candidate):
    monkeypatch.setattr(update_endpoint, "resolve_tenant_model", AsyncMock())
    kb = _FakeUpdateKB(source_type="file")
    current = {"version": "pdf-region-v2", "model": "openai/gpt-5.4-mini", "max_regions": 64}
    kb.source_config = {"file": {"image_text": current, "other_setting": "retain"}, "unrelated": "retain"}
    metadata = await _run_update(
        monkeypatch, kb, UpdateKnowledgeBaseRequest.model_validate({"description": "New description"})
    )
    assert kb.source_config["file"]["image_text"] == current
    assert metadata["requires_reindex"] is False
    unchanged = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest.model_validate({"image_text": current}))
    assert unchanged["requires_reindex"] is False
    changed = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest.model_validate({"image_text": candidate}))
    assert kb.saved and changed["requires_reindex"] is True
    assert changed["updated_fields"] == ["image_text"]
    assert kb.source_config == {
        "file": {"image_text": candidate, "other_setting": "retain"},
        "unrelated": "retain",
        "needs_reindex": True,
    }
    disabled = await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest(image_text=None))
    assert disabled["requires_reindex"] is True
    assert kb.source_config["file"] == {"other_setting": "retain"}


@pytest.mark.asyncio
async def test_image_policy_rejects_non_file_source_before_other_updates(monkeypatch):
    kb = _FakeUpdateKB(source_type="website")
    with pytest.raises(HTTPException) as rejected:
        await _run_update(monkeypatch, kb, UpdateKnowledgeBaseRequest(description="Must not persist", image_text=None))
    assert rejected.value.status_code == 400
    assert rejected.value.detail == "Image processing settings require a file knowledge base"
    assert not kb.saved and kb.description == "Test knowledge base"


def test_catalog_row_exposes_reindex_flag_from_source_config() -> None:
    row = {
        "id": "kb-id",
        "name": "Website KB",
        "description": "Website knowledge base",
        "config": {
            "source_type": "website",
            "source_config": {"needs_reindex": True, "website": {}},
        },
        "chunk_count": 0,
        "document_count": 0,
        "file_count": 0,
        "source_index_empty": False,
        "created_at": None,
        "updated_at": None,
        "enrichment_completed_at": None,
        "is_public": False,
        "created_by_user_id": None,
        "available": True,
    }

    assert list_get_endpoint._serialize_catalog_row(row)["requires_reindex"] is True


@pytest.mark.asyncio
async def test_unavailable_explicit_image_model_preserves_existing_configuration(monkeypatch):
    from fastapi import HTTPException

    from framework.services.tenant_llm_service import TenantModelPolicyError

    kb = _FakeUpdateKB(source_type="file")
    principal = _auth_user()
    existing = {"file": {"image_text": {"version": "pdf-region-v2", "model": "openai/gpt-5.4-mini"}}}
    kb.source_config = existing
    resolve = AsyncMock(side_effect=TenantModelPolicyError("Selected model is unavailable."))
    monkeypatch.setattr(update_endpoint, "resolve_tenant_model", resolve)
    body = UpdateKnowledgeBaseRequest.model_validate(
        {
            "description": "Must not persist",
            "image_text": {"version": "pdf-region-v2", "model": "anthropic/claude-sonnet-4-6"},
        }
    )
    with pytest.raises(HTTPException) as error:
        await _run_update(monkeypatch, kb, body, current_user=principal)
    assert error.value.status_code == 422
    assert error.value.detail == "Selected model is unavailable."
    assert kb.source_config is existing
    assert kb.description == "Test knowledge base"
    assert kb.saved is False
    resolve.assert_awaited_once_with(
        "syncly",
        "anthropic/claude-sonnet-4-6",
        principal=principal,
        allow_fallback=False,
        require_vision=True,
    )
