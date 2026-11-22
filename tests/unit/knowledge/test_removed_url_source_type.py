"""Stored knowledge bases with the removed ``url`` source type fail loudly instead of building."""

import pytest

from framework.knowledge.kb_config import RemovedKnowledgeSourceTypeError
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = [pytest.mark.unit]

_MESSAGE = (
    "Knowledge base 'Legacy URL KB' uses the removed 'url' source type. "
    "Recreate it as a website knowledge base and delete this one."
)


def _legacy_url_kb(source_paths: list[str] | None = None) -> KnowledgeBase:
    return make_knowledge_base(
        name="Legacy URL KB",
        description="stored before the url source type was removed",
        source_type="url",
        source_paths=["https://example.test/page"] if source_paths is None else source_paths,
        tenant="tenant-a",
    )


@pytest.mark.asyncio
async def test_runtime_initialization_rejects_url_source_type() -> None:
    kb = _legacy_url_kb()

    with pytest.raises(RemovedKnowledgeSourceTypeError) as exc:
        await kb.initialize()

    assert str(exc.value) == _MESSAGE
    assert kb._initialized is False


@pytest.mark.parametrize("source_paths", [["https://example.test/page"], []])
def test_source_rebuild_rejects_url_source_type_instead_of_reading_files(source_paths: list[str]) -> None:
    kb = _legacy_url_kb(source_paths)

    with pytest.raises(RemovedKnowledgeSourceTypeError) as exc:
        _ = kb.source

    assert str(exc.value) == _MESSAGE
