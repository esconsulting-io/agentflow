import json
import math
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints.knowledge_bases.processors import (
    MAX_KB_CHUNK_SIZE,
    parse_field_alphas,
    parse_url_patterns,
    resolve_kb_embedding_model,
    resolve_overlap_percentage,
    validate_chunking_parameters,
    validate_chunking_strategy,
    validate_kb_config,
    validate_website_crawl_config,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError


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
        parse_field_alphas('{"description": NaN}')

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


async def test_embedding_model_validation_rejects_whitespace_without_policy_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validator = AsyncMock()
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.validate_tenant_embedding_model",
        validator,
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.knowledge_bases.processors.validate_tenant_embedding_model",
        validator,
    )

    with pytest.raises(HTTPException) as exc:
        await resolve_kb_embedding_model(" openai/text-embedding-3-large", "tenant-a")

    assert exc.value.status_code == 422
    assert "non-empty model id" in exc.value.detail
    validator.assert_not_awaited()


async def test_embedding_model_validation_maps_tenant_policy_errors() -> None:
    from unittest.mock import patch

    validator = AsyncMock(side_effect=TenantModelPolicyError("model unavailable"))
    with (
        patch(
            "agentflow_core.llm.tenant_resolution.validate_tenant_embedding_model",
            validator,
        ),
        patch(
            "agentflow_core.app.endpoints.knowledge_bases.processors.validate_tenant_embedding_model",
            validator,
        ),
        pytest.raises(HTTPException) as exc,
    ):
        await resolve_kb_embedding_model("openai/text-embedding-3-large", "tenant-a")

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


async def test_kb_config_rejects_invalid_strategy_before_database_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected_lookup(_name: str, *, owner_scope):
        raise AssertionError("duplicate lookup should not run before request-shape validation")

    monkeypatch.setattr(
        "agentflow_core.app.endpoints.knowledge_bases.processors.knowledge_base_name_exists",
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


@pytest.mark.parametrize(
    ("model_id", "output_vector_size", "reason"),
    [
        (
            "openai/vendor-embedding-unknown-dim",
            None,
            "Embedding model 'openai/vendor-embedding-unknown-dim' has no known vector dimension, so its vectors "
            "cannot be stored.",
        ),
        (
            "openai/vendor-embedding-wide",
            3072,
            "Embedding model 'openai/vendor-embedding-wide' produces 3072-dimension vectors; stored vectors are "
            "1536-dimension, so the model must produce at most that many.",
        ),
    ],
)
async def test_embedding_model_validation_rejects_model_whose_vectors_cannot_be_stored(
    model_id: str, output_vector_size: int | None, reason: str
) -> None:
    from agentflow_core.extensions import register_platform_model_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.llm.embedding_dimensions import EmbeddingCapabilities
    from agentflow_core.llm.model_registry import ModelSpec

    snapshot = extension_contribution_registry.snapshot()
    try:
        register_platform_model_policy(
            "kb-dimension-test",
            model_specs={
                model_id: ModelSpec(
                    name="Vendor embedding",
                    context_window=8191,
                    provider="openai",
                    description="Extension embedding model",
                    embedding=EmbeddingCapabilities(output_vector_size) if output_vector_size is not None else None,
                    released_at="2026-01-01",
                )
            },
            platform_model_replacements={},
        )

        with pytest.raises(HTTPException) as exc:
            await resolve_kb_embedding_model(model_id, None)
    finally:
        extension_contribution_registry.restore(snapshot)

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        f"{reason} A knowledge base cannot index with it; choose an embedding model whose vectors fit."
    )


async def test_embedding_model_validation_accepts_every_supported_catalog_model() -> None:
    from agentflow_core.llm.model_registry import get_supported_embedding_model_ids

    for model_id in get_supported_embedding_model_ids():
        await resolve_kb_embedding_model(model_id, None)


@pytest.mark.parametrize("model,known", [("vertex_ai/text-embedding-004", True), ("other/text-embedding-004", False)])
async def test_declared_legacy_embedding_route_keeps_width_without_provider_borrowing(model, known):
    from agentflow_core.extensions import register_platform_model_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.llm.model_registry import ModelSpec

    snapshot = extension_contribution_registry.snapshot()
    try:
        register_platform_model_policy(
            "legacy-embedding-route",
            model_specs={
                model: ModelSpec(
                    name="Legacy embeddings",
                    context_window=8192,
                    provider=model.split("/")[0],
                    released_at="2026-01-01",
                )
            },
            platform_model_replacements={},
        )
        if known:
            assert await resolve_kb_embedding_model(model, None) == model
        else:
            with pytest.raises(HTTPException) as error:
                await resolve_kb_embedding_model(model, None)
            assert error.value.status_code == 422
            assert "has no known vector dimension" in error.value.detail
    finally:
        extension_contribution_registry.restore(snapshot)
