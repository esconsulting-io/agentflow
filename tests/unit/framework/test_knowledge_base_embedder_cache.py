from __future__ import annotations

import pytest

from framework.context.tool_context import clear_context
from framework.knowledge import knowledge_base as knowledge_base_module
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def clear_shared_embedder_cache():
    knowledge_base_module._shared_embedders.clear()
    clear_context()
    yield
    knowledge_base_module._shared_embedders.clear()
    clear_context()


def _knowledge_base(name: str, *, tenant: str) -> KnowledgeBase:
    return make_knowledge_base(
        name=name,
        description=f"{name} description",
        source_paths=[],
        tenant=tenant,
    )


def test_shared_embedder_cache_is_tenant_scoped() -> None:
    tenant_a_embedder = _knowledge_base("tenant-a-docs", tenant="tenant-a").embedder
    tenant_a_second_embedder = _knowledge_base("tenant-a-wiki", tenant="tenant-a").embedder
    tenant_b_embedder = _knowledge_base("tenant-b-docs", tenant="tenant-b").embedder

    assert tenant_a_second_embedder is tenant_a_embedder
    assert tenant_b_embedder is not tenant_a_embedder
    assert {key[0] for key in knowledge_base_module._shared_embedders} == {"tenant-a", "tenant-b"}
