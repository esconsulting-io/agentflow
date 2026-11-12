import json
import math
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases.processors import (
    MAX_KB_CHUNK_SIZE,
    parse_field_alphas,
    parse_url_patterns,
    resolve_overlap_percentage,
    validate_chunking_parameters,
    validate_chunking_strategy,
    validate_kb_config,
    validate_kb_embedding_model,
    validate_website_crawl_config,
)
from framework.services.tenant_llm_service import TenantModelPolicyError


def test_parse_url_patterns_preserves_exact_values() -> None:
    payload = json.dumps(["docs", "pricing"])

    assert parse_url_patterns(payload, "include_patterns") == ["docs", "pricing"]


def test_parse_url_patterns_rejects_values_that_need_repair() -> None:
    with pytest.raises(HTTPException) as exc:
        parse_url_patterns(json.dumps([" docs "]), "include_patterns")
    assert exc.value.status_code == 400
    assert "surrounding whitespace" in exc.value.detail

    with pytest.raises(HTTPException) as exc:
        parse_url_patterns(json.dumps([""]), "include_patterns")
    assert exc.value.status_code == 400
    assert "empty values" in exc.value.detail

    with pytest.raises(HTTPException) as exc:
        parse_url_patterns(json.dumps(["docs", "docs"]), "include_patterns")
    assert exc.value.status_code == 400
    assert "duplicate values" in exc.value.detail


def test_parse_url_patterns_rejects_excessive_patterns() -> None:
    payload = json.dumps([f"p-{i}" for i in range(51)])

    with pytest.raises(HTTPException) as exc:
        parse_url_patterns(payload, "include_patterns")

    assert exc.value.status_code == 400
    assert "at most 50 patterns" in exc.value.detail


def test_parse_url_patterns_allows_exact_pattern_limit() -> None:
    payload = json.dumps([f"p-{i}" for i in range(50)])

    assert parse_url_patterns(payload, "include_patterns") == [f"p-{i}" for i in range(50)]


def test_parse_field_alphas_rejects_non_finite_numbers() -> None:
    with pytest.raises(HTTPException) as exc:
        parse_field_alphas('{"summary": NaN}')

    assert exc.value.status_code == 400
    assert "must be a number between 0 and 1" in exc.value.detail


def test_overlap_and_crawl_config_reject_non_finite_numbers() -> None:
    with pytest.raises(HTTPException):
        resolve_overlap_percentage(chunk_size=1000, overlap_percentage=math.nan)

    with pytest.raises(HTTPException):
        validate_website_crawl_config(max_crawl_depth=1, max_crawl_pages=1, crawl_delay=math.inf)


def test_chunk_overlap_rejects_impossible_values_instead_of_clamping() -> None:
    with pytest.raises(HTTPException) as exc:
        resolve_overlap_percentage(chunk_size=1000, overlap_percentage=0.15, chunk_overlap=1000)

    assert exc.value.status_code == 400
    assert "less than chunk_size" in exc.value.detail


def test_website_crawl_config_allows_seed_only_without_delay() -> None:
    validate_website_crawl_config(max_crawl_depth=0, max_crawl_pages=1, crawl_delay=0)


def test_legacy_chunk_overlap_with_auto_chunk_size_is_unprocessable() -> None:
    with pytest.raises(HTTPException) as exc:
        resolve_overlap_percentage(chunk_size=None, overlap_percentage=0.15, chunk_overlap=300)

    assert exc.value.status_code == 422
    assert "chunk_overlap requires an explicit chunk_size" in exc.value.detail


@pytest.mark.asyncio
async def test_embedding_model_validation_rejects_whitespace_without_policy_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validator = AsyncMock()
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.validate_tenant_embedding_model",
        validator,
    )

    with pytest.raises(HTTPException) as exc:
        await validate_kb_embedding_model(" openai/text-embedding-3-large", "tenant-a")

    assert exc.value.status_code == 422
    assert "non-empty model id" in exc.value.detail
    validator.assert_not_awaited()


@pytest.mark.asyncio
async def test_embedding_model_validation_maps_tenant_policy_errors() -> None:
    from unittest.mock import patch

    validator = AsyncMock(side_effect=TenantModelPolicyError("model unavailable"))
    with (
        patch(
            "framework.services.tenant_llm_service.validate_tenant_embedding_model",
            validator,
        ),
        pytest.raises(HTTPException) as exc,
    ):
        await validate_kb_embedding_model("openai/text-embedding-3-large", "tenant-a")

    assert exc.value.status_code == 422
    assert exc.value.detail == "model unavailable"


def test_auto_chunk_size_passes_chunking_validation() -> None:
    validate_chunking_parameters(chunk_size=None, overlap_percentage=0.15, chunking_strategy="recursive")

    assert resolve_overlap_percentage(chunk_size=None, overlap_percentage=0.15) == 0.15


def test_chunking_validation_matches_chunking_model_limits() -> None:
    validate_chunking_parameters(
        chunk_size=MAX_KB_CHUNK_SIZE,
        overlap_percentage=0.15,
        chunking_strategy="recursive",
    )

    with pytest.raises(HTTPException) as exc:
        validate_chunking_parameters(
            chunk_size=MAX_KB_CHUNK_SIZE + 1,
            overlap_percentage=0.15,
            chunking_strategy="recursive",
        )

    assert exc.value.status_code == 400
    assert f"between 100 and {MAX_KB_CHUNK_SIZE}" in exc.value.detail


@pytest.mark.parametrize("strategy", ["made-up"])
def test_chunking_strategy_validation_rejects_unknown_values(strategy: str) -> None:
    with pytest.raises(HTTPException) as exc:
        validate_chunking_strategy(strategy)

    assert exc.value.status_code == 400
    assert "Invalid chunking_strategy" in exc.value.detail


@pytest.mark.asyncio
async def test_kb_config_rejects_invalid_strategy_before_database_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected_lookup(_name: str):
        raise AssertionError("duplicate lookup should not run before request-shape validation")

    monkeypatch.setattr(
        "app.endpoints.knowledge_bases.helpers.get_kb_by_name_from_database",
        _unexpected_lookup,
    )

    with pytest.raises(HTTPException) as exc:
        await validate_kb_config(
            name="kb",
            description="",
            chunk_size=1000,
            overlap_percentage=0.15,
            vector_db_type="pgvector",
            chunking_strategy="made-up",
        )

    assert exc.value.status_code == 400
    assert "Invalid chunking_strategy" in exc.value.detail


@pytest.mark.asyncio
async def test_kb_config_rejects_duplicate_name_when_existing_kb_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup = AsyncMock(return_value=object())
    monkeypatch.setattr(
        "app.endpoints.knowledge_bases.helpers.load_knowledge_base_by_name",
        lookup,
    )

    with pytest.raises(HTTPException) as exc:
        await validate_kb_config(
            name="disabled-kb",
            description="",
            chunk_size=1000,
            overlap_percentage=0.15,
            vector_db_type="pgvector",
            chunking_strategy="recursive",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Knowledge base 'disabled-kb' already exists"
    lookup.assert_awaited_once_with(
        "disabled-kb",
        include_unavailable=True,
        owner_scope=None,
    )


@pytest.mark.asyncio
async def test_kb_config_checks_duplicate_names_only_within_the_owner_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.plugins.contracts import ScopeRef

    account = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1")
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "app.endpoints.knowledge_bases.helpers.load_knowledge_base_by_name",
        lookup,
    )

    await validate_kb_config(
        name="Parking Policy",
        description="",
        chunk_size=1000,
        overlap_percentage=0.15,
        vector_db_type="pgvector",
        chunking_strategy="recursive",
        owner_scope=account,
    )

    lookup.assert_awaited_once_with(
        "Parking Policy",
        include_unavailable=True,
        owner_scope=account,
    )
