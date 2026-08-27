import io
from unittest.mock import AsyncMock

from fastapi import BackgroundTasks, HTTPException, Request, Response, UploadFile
from pydantic import ValidationError
import pytest

from app.endpoints.knowledge_bases import (
    create_from_files as create_files_endpoint,
    create_from_url as create_url_endpoint,
    update as update_endpoint,
)
from app.endpoints.knowledge_bases.update import UpdateKnowledgeBaseRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.models.enums import AnimationType
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str = "syncly") -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name=tenant_name,
        token_scopes=["agentflow:admin"],
    )


class _FakeFileKB:
    def __init__(self) -> None:
        self.id = "kb-id"
        self.name = "File KB"
        self.description = "File knowledge base"
        self.source_config: dict[str, object] = {}
        self.source_type = "file"
        self.source_paths: list[str] = []
        self.chunk_size = 1000
        self.overlap_percentage = 0.15
        self.animation_type = "none"
        self.updated_at = None
        self._tenant = "syncly"
        self.saved = False

    async def save_to_database(self) -> None:
        self.saved = True

    def to_dict(self) -> dict[str, object]:
        return {"animation_type": self.animation_type}


@pytest.mark.parametrize("animation_type", ["sparkle", "PULSE_DEFAULT", " none ", "", "spin"])
def test_update_request_rejects_unsupported_animation_type(animation_type: str) -> None:
    with pytest.raises(ValidationError, match="animation_type must be one of"):
        UpdateKnowledgeBaseRequest(animation_type=animation_type)


@pytest.mark.parametrize("animation_type", sorted(member.value for member in AnimationType))
def test_update_request_accepts_every_supported_animation_type(animation_type: str) -> None:
    assert UpdateKnowledgeBaseRequest(animation_type=animation_type).animation_type == animation_type


@pytest.mark.asyncio
async def test_update_endpoint_persists_valid_animation_type(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeFileKB()

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, *, write: bool = False) -> _FakeFileKB:
        assert write is True
        return kb

    monkeypatch.setattr(update_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(update_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await update_endpoint.update_knowledge_base(
        UpdateKnowledgeBaseRequest(animation_type="pulse_default"),
        id="kb-id",
        current_user=_auth_user(),
    )

    assert kb.animation_type == "pulse_default"
    assert kb.saved is True
    assert response["updated_fields"] == ["animation_type"]


@pytest.mark.asyncio
async def test_create_from_files_rejects_unsupported_animation_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Creation must enforce the same animation-type contract as update."""
    monkeypatch.chdir(tmp_path)
    import framework.knowledge.creation as creation_module

    monkeypatch.setattr(creation_module, "creation_operations_enabled", lambda: False)
    validate_kb_config = AsyncMock()
    monkeypatch.setattr(create_files_endpoint, "validate_kb_config", validate_kb_config)

    with pytest.raises(HTTPException) as exc:
        await create_files_endpoint.create_kb_from_files(
            request=Request({"type": "http", "headers": []}),
            response=Response(),
            files=[UploadFile(file=io.BytesIO(b"hello"), filename="notes.txt")],
            archive=None,
            archive_bytes=None,
            name="Animated KB",
            description="",
            tags="",
            group="Knowledge Bases",
            icon=None,
            icon_color=None,
            animation_type="sparkle",
            chunk_size=1000,
            overlap_percentage=0.15,
            chunk_overlap=None,
            chunking_strategy=None,
            embedding_model=None,
            vector_db_type="pgvector",
            enable_llm_enrichment=False,
            enrichment_schema=None,
            chunk_context_model=None,
            reranker_model=None,
            multi_vector_fields=None,
            kb_metadata=None,
            default_title_alpha=None,
            default_field_alphas=None,
            current_user=_auth_user(),
            idempotency_key=None,
        )

    assert exc.value.status_code == 422
    assert "animation_type must be one of" in exc.value.detail
    validate_kb_config.assert_not_awaited()
    assert not (tmp_path / "uploads").exists()


@pytest.mark.asyncio
async def test_create_from_url_rejects_unsupported_animation_type(monkeypatch: pytest.MonkeyPatch) -> None:
    import framework.knowledge.creation as creation_module

    monkeypatch.setattr(creation_module, "creation_operations_enabled", lambda: False)
    monkeypatch.setattr(create_url_endpoint, "assert_url_fetch_allowed", AsyncMock(return_value="https://example.com"))
    validate_kb_config = AsyncMock()
    monkeypatch.setattr(create_url_endpoint, "validate_kb_config", validate_kb_config)

    with pytest.raises(HTTPException) as exc:
        await create_url_endpoint.create_kb_from_url(
            request=Request({"type": "http", "headers": []}),
            background_tasks=BackgroundTasks(),
            response=Response(),
            name="Animated KB",
            description="",
            website_url="https://example.com",
            tags="",
            group="Knowledge Bases",
            icon=None,
            icon_color=None,
            animation_type="sparkle",
            chunk_size=1000,
            overlap_percentage=0.125,
            chunk_overlap=None,
            chunking_strategy="html",
            embedding_model=None,
            vector_db_type="pgvector",
            max_crawl_depth=3,
            max_crawl_pages=20,
            crawl_delay=1.0,
            exclude_patterns=None,
            include_patterns=None,
            enable_llm_enrichment=False,
            enrichment_schema=None,
            chunk_context_model=None,
            reranker_model=None,
            multi_vector_fields=None,
            kb_metadata=None,
            default_title_alpha=None,
            default_field_alphas=None,
            current_user=_auth_user(),
            idempotency_key=None,
        )

    assert exc.value.status_code == 422
    assert "animation_type must be one of" in exc.value.detail
    validate_kb_config.assert_not_awaited()
