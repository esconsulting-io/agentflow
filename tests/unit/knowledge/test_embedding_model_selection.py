from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.knowledge.kb_config import parse_stored_config
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint, build_kb_config_dict
from agentflow_core.knowledge.multi_kb_search import search_knowledge_bases
from agentflow_core.knowledge.search_models import SearchParams
from agentflow_core.knowledge_errors import SearchError
from agentflow_core.llm.embedding_dimensions import EMBEDDING_STORAGE_DIMENSION
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from tests.fixtures.knowledge_bases import make_knowledge_base


def test_kb_cache_fingerprint_names_the_stored_embedding_model_not_the_process_embedder() -> None:
    small = make_knowledge_base(embedding_model="openai/text-embedding-3-small")
    large = make_knowledge_base(embedding_model="openai/text-embedding-3-large")
    warm = make_knowledge_base(embedding_model="openai/text-embedding-3-small")
    warm._embedder = SimpleNamespace(model="openai/text-embedding-3-large", effective_model="bedrock/other")

    assert build_kb_cache_fingerprint(small) != build_kb_cache_fingerprint(large)
    assert build_kb_cache_fingerprint(warm) == build_kb_cache_fingerprint(small)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("default_title_alpha", 0.7),
        ("default_field_alphas", {"description": 0.4}),
        ("contextual_batch_size", 3),
        ("reranker_model", "cohere/rerank-v3.5"),
        ("reranker_top_n", 4),
    ],
)
def test_search_time_settings_do_not_change_the_kb_cache_fingerprint(setting: str, value: object) -> None:
    kb = make_knowledge_base(multi_vector_fields=["description"])
    before = build_kb_cache_fingerprint(kb)

    setattr(kb, setting, value)

    assert build_kb_cache_fingerprint(kb) == before


def test_explicit_embedding_model_is_persisted_and_enforced() -> None:
    kb = make_knowledge_base(embedding_model="openai/text-embedding-3-large")

    assert build_kb_config_dict(kb)["embedding_model"] == "openai/text-embedding-3-large"
    assert kb.embedder.model == "openai/text-embedding-3-large"
    assert kb.embedder.dimensions == EMBEDDING_STORAGE_DIMENSION
    assert kb.embedder.enforce_tenant_model_policy is True


async def test_search_fails_closed_while_the_tenant_disallows_the_stored_embedding_model() -> None:
    allowed = [False]
    kb = make_knowledge_base(embedding_model="openai/text-embedding-3-large")

    async def prepare_model(_tenant_id: str) -> str:
        if not allowed[0]:
            raise TenantModelPolicyError("Model 'openai/text-embedding-3-large' is disabled in tenant 'tenant-a'.")
        return "openai/text-embedding-3-large"

    kb._embedder = SimpleNamespace(model="openai/text-embedding-3-large", prepare_model=prepare_model)
    kb._initialized = True

    with pytest.raises(SearchError, match="no longer allowed for this tenant. Reindex"):
        await search_knowledge_bases([kb], SearchParams(query="what changed?"), limit=5)

    allowed[0] = True

    await kb._require_allowed_embedding_model()
    assert kb.embedding_model == "openai/text-embedding-3-large"


async def test_search_fails_closed_when_the_stored_index_is_stale() -> None:
    kb = make_knowledge_base()
    kb._db_backed = True
    kb._embedder = SimpleNamespace(
        model=kb.embedding_model,
        initialize=AsyncMock(),
        prepare_model=AsyncMock(return_value=kb.embedding_model),
    )
    vector_db = SimpleNamespace(document_count=AsyncMock(return_value=1))
    kb._create_vector_db = lambda: vector_db  # type: ignore[method-assign]
    kb._is_cache_valid = AsyncMock(return_value=False)

    await kb.initialize()

    with pytest.raises(SearchError, match="index is out of date or incomplete"):
        await search_knowledge_bases([kb], SearchParams(query="anything"), limit=5)


@pytest.mark.parametrize("weights", [{}, {"context": 0.0}, {"context": 0.35, "description": 0.15}])
def test_stored_context_weights_are_not_silently_replaced_by_new_creation_defaults(weights):
    original = make_knowledge_base(contextual_model="test/context", multi_vector_fields=["context", "description"])
    config = build_kb_config_dict(original)
    config["default_field_alphas"] = weights
    parsed, _ = parse_stored_config(config)
    assert parsed.default_field_alphas == weights
    assert parsed.config_dump()["default_field_alphas"] == weights
