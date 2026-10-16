"""Per-file chunking resolution: extension-derived YAML strategy with KB-level overrides."""

from pathlib import Path

import pytest

from framework.knowledge.chunking import (
    ChunkingOverrides,
    ChunkingStrategy,
    get_document_type_config,
    resolve_chunking_config,
)
from framework.knowledge.knowledge_base import KnowledgeBase

pytestmark = pytest.mark.unit

MARKDOWN_TEXT = "# Guide\n\nIntro paragraph about the rollout.\n\n## Setup\n\nInstall the tool and run it once.\n"


def _file_kb(paths: list[str], **kwargs) -> KnowledgeBase:
    return KnowledgeBase(
        name="per-file-resolution",
        description="",
        source_paths=paths,
        source_type="file",
        **kwargs,
    )


async def _strategies_by_extension(kb: KnowledgeBase) -> dict[str, set[str]]:
    strategies: dict[str, set[str]] = {}
    async for doc in kb._create_source().load():
        suffix = Path(doc.metadata["source_file"]).suffix
        strategies.setdefault(suffix, set()).add(doc.metadata["chunking_strategy"])
    return strategies


@pytest.mark.asyncio
async def test_md_file_in_file_kb_uses_markdown_strategy(tmp_path: Path) -> None:
    """Markdown headings must remain in indexed content so title searches can find the source."""
    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)

    documents = [doc async for doc in _file_kb([str(md_path)])._create_source().load()]

    assert {doc.metadata["chunking_strategy"] for doc in documents} == {"markdown"}
    assert [doc.content.splitlines()[0].rstrip() for doc in documents] == ["# Guide", "## Setup"]


@pytest.mark.asyncio
async def test_mixed_extensions_resolve_strategy_per_file(tmp_path: Path) -> None:
    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)
    txt_path = tmp_path / "notes.txt"
    txt_path.write_text("Plain notes about the rollout process and its owners.")

    strategies = await _strategies_by_extension(_file_kb([str(md_path), str(txt_path)]))

    assert strategies == {".md": {"markdown"}, ".txt": {"recursive"}}


@pytest.mark.asyncio
async def test_csv_file_resolves_to_character_strategy(tmp_path: Path) -> None:
    """.csv must reach the YAML 'csv' document type (character windows), not the text default."""
    csv_path = tmp_path / "metrics.csv"
    csv_path.write_text("city,population\nHalifax,439819\nDartmouth,92301\n")

    strategies = await _strategies_by_extension(_file_kb([str(csv_path)]))

    assert strategies == {".csv": {"character"}}


@pytest.mark.asyncio
async def test_explicit_kb_strategy_overrides_per_file_strategy(tmp_path: Path) -> None:
    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)

    strategies = await _strategies_by_extension(_file_kb([str(md_path)], chunking_strategy="character"))

    assert strategies == {".md": {"character"}}


def test_kb_size_and_overlap_always_override_yaml_per_type_values() -> None:
    config = resolve_chunking_config("markdown", ChunkingOverrides(chunk_size=512, overlap=0.125))

    assert config.chunk_size == 512
    assert config.overlap == 0.125
    assert config.strategy is ChunkingStrategy.MARKDOWN


def test_strategy_override_only_applies_when_set() -> None:
    unset = resolve_chunking_config("code", ChunkingOverrides(chunk_size=800, overlap=0.1))
    explicit = resolve_chunking_config(
        "code", ChunkingOverrides(chunk_size=800, overlap=0.1, strategy=ChunkingStrategy.RECURSIVE)
    )

    assert unset.strategy is ChunkingStrategy.CODE
    assert explicit.strategy is ChunkingStrategy.RECURSIVE


def test_document_type_config_lookup_returns_fresh_copy() -> None:
    mutated = get_document_type_config("markdown")
    mutated.chunk_size = 1

    assert get_document_type_config("markdown").chunk_size != 1
