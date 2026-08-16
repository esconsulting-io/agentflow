"""Auto chunk sizing: ``chunk_size=None`` resolves each file's per-type YAML default size."""

from pathlib import Path

import pytest

from framework.knowledge.chunking import ChunkingOverrides, ChunkingStrategy, resolve_chunking_config
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint, build_kb_config_dict
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.sources import file as file_source

pytestmark = pytest.mark.unit

MARKDOWN_TEXT = "# Guide\n\nIntro paragraph about the rollout.\n\n## Setup\n\nInstall the tool and run it once.\n"


def _kb(paths: list[str], **kwargs) -> KnowledgeBase:
    return KnowledgeBase(
        name="auto-chunk-size",
        description="",
        source_paths=paths,
        source_type="file",
        **kwargs,
    )


def _stub_pdf_extraction(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Materialize a .pdf source backed by a one-page ``fitz`` stub.

    The unit-test environment replaces PyMuPDF with a minimal ``fitz`` stub
    (tests/conftest.py) that cannot serve the PDF reader; this richer stand-in
    lets the real extraction path run, and per-file chunking resolution — the
    surface under test — operates on the extracted text.
    """
    import sys
    import types

    path.write_bytes(b"%PDF-placeholder")

    class _FakePage:
        def get_text(self) -> str:
            return "Rollout guide text extracted from the pdf corpus."

    class _FakeFitzDoc:
        metadata: dict = {}
        page_count = 1

        def __len__(self) -> int:
            return 1

        def load_page(self, _index: int) -> _FakePage:
            return _FakePage()

        def close(self) -> None:
            pass

    fitz_stub = types.ModuleType("fitz")
    fitz_stub.open = lambda *_args, **_kwargs: _FakeFitzDoc()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fitz", fitz_stub)


async def _resolved_sizes_by_document_type(kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Record the chunk size each file's chunking config resolves to during ingestion."""
    real_resolve = file_source.resolve_chunking_config
    resolved: dict[str, int] = {}

    def _spy(document_type: str, overrides: ChunkingOverrides):
        config = real_resolve(document_type, overrides)
        resolved[document_type] = config.chunk_size
        return config

    monkeypatch.setattr(file_source, "resolve_chunking_config", _spy)
    async for _doc in kb._create_source().load():
        pass
    return resolved


@pytest.mark.asyncio
async def test_auto_chunk_size_resolves_per_file_type_yaml_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)
    pdf_path = tmp_path / "guide.pdf"
    _stub_pdf_extraction(pdf_path, monkeypatch)

    resolved = await _resolved_sizes_by_document_type(_kb([str(md_path), str(pdf_path)], chunk_size=None), monkeypatch)

    # config/chunking_defaults.yaml: markdown=1000, pdf=1400.
    assert resolved == {"markdown": 1000, "pdf": 1400}


@pytest.mark.asyncio
async def test_explicit_chunk_size_overrides_uniformly_across_file_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)
    pdf_path = tmp_path / "guide.pdf"
    _stub_pdf_extraction(pdf_path, monkeypatch)

    resolved = await _resolved_sizes_by_document_type(_kb([str(md_path), str(pdf_path)], chunk_size=800), monkeypatch)

    assert resolved == {"markdown": 800, "pdf": 800}


def test_explicit_mode_overlap_is_byte_identical_to_legacy_precomputation() -> None:
    """The legacy path computed ``int(chunk_size * pct)`` once at config build
    and passed the absolute through; chunkers now compute
    ``int(resolved_size * fraction)`` themselves. 999 * 0.15 = 149.85 pins
    truncation — any rounding drift here would silently rechunk every existing
    KB (all persisted KBs predate auto sizing, so all are in explicit mode)."""
    from framework.knowledge.chunking import RecursiveChunker

    config = resolve_chunking_config("markdown", ChunkingOverrides(chunk_size=999, overlap=0.15))

    assert config.chunk_size == 999
    assert RecursiveChunker(config)._calculate_overlap(config.chunk_size) == int(999 * 0.15) == 149


def test_resolve_keeps_yaml_size_and_applies_overlap_fraction_when_size_is_auto() -> None:
    config = resolve_chunking_config("markdown", ChunkingOverrides(chunk_size=None, overlap=0.2))

    assert config.chunk_size == 1000
    assert config.overlap == 0.2
    assert config.strategy is ChunkingStrategy.MARKDOWN


def test_auto_kb_overrides_carry_size_none_and_overlap_fraction() -> None:
    overrides = _kb([], chunk_size=None, overlap_percentage=0.2)._chunking_overrides()

    assert overrides.chunk_size is None
    assert overrides.overlap == 0.2


def test_cache_fingerprint_distinguishes_auto_from_explicit_default_size() -> None:
    auto_kb = _kb([], chunk_size=None)
    explicit_kb = _kb([], chunk_size=1200)
    explicit_kb._id = auto_kb._id

    assert build_kb_cache_fingerprint(auto_kb) != build_kb_cache_fingerprint(explicit_kb)


def test_auto_chunk_size_round_trips_as_null_through_persisted_config() -> None:
    persisted = build_kb_config_dict(_kb([], chunk_size=None))

    assert persisted["chunk_size"] is None
    assert _kb([], chunk_size=persisted["chunk_size"]).to_dict()["chunk_size"] is None
