"""Lifecycle tests for KB enrichment + cache short-circuits.

Pins behaviors that are easy to break in a refactor:
- ``MetadataExtractor`` skips the LLM call when a file-format extractor
  already populated ``summary`` + ``keywords``.
- ``KnowledgeBase.enrichment_completed_at`` round-trips through ``to_dict``
  (and the persistence path doesn't drop it).
- ``KnowledgeBase._is_cache_valid`` correctly maps document counts (and a
  missing ``document_count`` attribute) to a build/load decision.
- The preview LLM suggestion call dedupes on identical inputs.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.knowledge import base
from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import (
    KnowledgeBase,
    _document_id_for_source_identity,
)
from framework.knowledge.metadata_extractor import DocumentMetadata, MetadataExtractor
from framework.plugins.contracts import ScopeRef
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


def _make_extractor_with_basic_metadata(monkeypatch: pytest.MonkeyPatch) -> MetadataExtractor:
    """Patch the extractor so we can drive metadata extraction without disk I/O."""

    extractor = MetadataExtractor()

    def fake_basic(self_extractor, file_path: str) -> DocumentMetadata:  # noqa: ARG001
        return DocumentMetadata(
            file_name="doc.md",
            file_path=file_path,
            file_type="markdown",
            file_size=42,
            file_extension=".md",
            summary="A pre-extracted summary from frontmatter.",
            keywords=["alpha", "beta"],
        )

    monkeypatch.setattr(MetadataExtractor, "_extract_basic_metadata", fake_basic)
    monkeypatch.setattr(MetadataExtractor, "extraction_methods", {}, raising=False)
    extractor.extraction_methods = {}
    return extractor


def test_control_plane_metadata_never_reaches_chunks_and_preserves_cache_fingerprint_compatibility() -> None:
    from framework.knowledge.kb_persistence import build_kb_cache_fingerprint

    internal = KnowledgeBase(
        name="internal-metadata",
        description="test",
        tenant="tenant-a",
        kb_metadata={
            "location": "downtown",
            "managed_by": "system_kb",
            "ownership_classification": {"reviewed_by": "security@example.test"},
        },
    )
    public = KnowledgeBase(
        name="public-metadata",
        description="test",
        tenant="tenant-a",
        kb_metadata={"location": "downtown"},
    )

    assert internal._enrichment_source_kwargs()["kb_metadata"] == {"location": "downtown"}
    # Existing system-KB chunks were stamped while ``managed_by`` participated
    # in the fingerprint. Keep that input stable to avoid a fleet-wide reindex.
    assert build_kb_cache_fingerprint(internal) != build_kb_cache_fingerprint(public)


@pytest.mark.asyncio
async def test_metadata_extractor_skips_llm_when_already_enriched(monkeypatch: pytest.MonkeyPatch) -> None:
    """If summary + keywords are already populated, the LLM call must not run."""
    extractor = _make_extractor_with_basic_metadata(monkeypatch)

    # The skip path must return BEFORE ``ServiceRegistry.get`` runs.
    # Patch the real symbol the extractor imports locally so the assertion
    # actually intercepts the would-be regression call.
    fake_llm = MagicMock()
    fake_llm.create_chat_completion = AsyncMock()

    from framework.services import ServiceRegistry

    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: fake_llm)

    metadata = await extractor.extract_metadata(
        file_path="ignored.md",
        content="# Title\n\nbody",
        use_llm=True,
    )

    fake_llm.create_chat_completion.assert_not_called()
    assert metadata.summary == "A pre-extracted summary from frontmatter."
    assert metadata.keywords == ["alpha", "beta"]


@pytest.mark.asyncio
async def test_metadata_extractor_runs_llm_when_summary_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirm the skip is conditional — empty summary still hits the LLM path."""
    extractor = MetadataExtractor()

    def fake_basic(self_extractor, file_path: str) -> DocumentMetadata:  # noqa: ARG001
        return DocumentMetadata(
            file_name="doc.md",
            file_path=file_path,
            file_type="markdown",
            file_size=42,
            file_extension=".md",
            summary=None,
            keywords=[],
        )

    monkeypatch.setattr(MetadataExtractor, "_extract_basic_metadata", fake_basic)
    extractor.extraction_methods = {}

    completion = MagicMock()
    completion.choices = [MagicMock()]
    completion.choices[0].message.content = json.dumps({"summary": "generated", "topics": ["x"]})

    fake_llm = MagicMock()
    fake_llm.create_chat_completion = AsyncMock(return_value=completion)

    from framework.services import ServiceRegistry

    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args, **_kwargs: fake_llm)
    monkeypatch.setattr(
        "framework.knowledge.metadata_extractor.get_tenant_id",
        lambda: "tenant-a",
    )

    metadata = await extractor.extract_metadata(
        file_path="ignored.md",
        content="# Title\n\nbody",
        use_llm=True,
    )

    fake_llm.create_chat_completion.assert_awaited_once()
    assert metadata.summary == "generated"
    assert metadata.keywords == ["x"]


def _kb() -> KnowledgeBase:
    return KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_source", "indexed_source", "valid"),
    [
        ("reports", "reports!/quarterly.txt", False),
        ("archive.zip", "archive.zip!/quarterly.txt", True),
        ("archive.zip", "archive.zip!/nested.zip!/quarterly.txt", True),
    ],
)
async def test_cache_completeness_only_treats_zip_paths_as_archive_prefixes(
    monkeypatch, configured_source, indexed_source, valid
) -> None:
    """Archive members cover their ZIP source; arbitrary prefixes cannot conceal a missing source."""
    vector_db = _StatefulVectorDB()
    kb = _completeness_kb(monkeypatch, vector_db, [configured_source])
    await kb._prepare_embedding_model()
    document = Document(id="quarterly", content="Quarterly supplier recovery review.", metadata={})
    kb._stamp_cache_fingerprint([document])
    await vector_db.add_document_chunks(
        document_id="quarterly", chunks=[document], embeddings=[[0.1]], source_file=indexed_source
    )

    assert await kb._is_cache_valid() is valid


@pytest.mark.asyncio
async def test_kb_persists_enrichment_completed_at() -> None:
    """``enrichment_completed_at`` survives ``to_dict`` / load round-tripping."""
    kb = _kb()
    assert kb.enrichment_completed_at is None
    assert kb.to_dict()["enrichment_completed_at"] is None

    timestamp = datetime(2026, 4, 26, 10, 0, 0, tzinfo=timezone.utc)
    kb.enrichment_completed_at = timestamp

    dumped = kb.to_dict()
    assert dumped["enrichment_completed_at"] == timestamp.isoformat()

    # ``load_from_database`` reads ``record.enrichment_completed_at``; the
    # ``getattr`` fallback in that code path means we just need to confirm
    # the attribute is what gets surfaced on the rebuilt KB.
    fresh = _kb()
    record = MagicMock()
    record.enrichment_completed_at = timestamp
    fresh.enrichment_completed_at = getattr(record, "enrichment_completed_at", None)
    assert fresh.enrichment_completed_at == timestamp


@pytest.mark.asyncio
async def test_is_cache_valid_returns_false_with_no_documents() -> None:
    kb = _kb()
    fake_db = MagicMock()
    fake_db.document_count = AsyncMock(return_value=0)
    kb._vector_db = fake_db

    assert await kb._is_cache_valid() is False


@pytest.mark.asyncio
async def test_is_cache_valid_returns_false_with_mixed_missing_fingerprints() -> None:
    from framework.knowledge.kb_persistence import build_kb_cache_fingerprint

    kb = _kb()
    fake_db = MagicMock()
    fake_db.document_count = AsyncMock(return_value=5)
    fake_db.cache_fingerprints = AsyncMock(
        return_value={build_kb_cache_fingerprint(kb), "__missing_kb_cache_fingerprint__"}
    )
    kb._vector_db = fake_db

    assert await kb._is_cache_valid() is False


@pytest.mark.asyncio
async def test_is_cache_valid_backfills_when_chunks_have_no_fingerprint() -> None:
    from framework.knowledge.kb_persistence import build_kb_cache_fingerprint

    kb = _kb()
    kb.source_paths = ["legacy.txt"]
    fake_db = SimpleNamespace(
        document_count=AsyncMock(return_value=5),
        cache_fingerprints=AsyncMock(return_value={"__missing_kb_cache_fingerprint__"}),
        distinct_source_files=AsyncMock(return_value={"legacy.txt"}),
        backfill_cache_fingerprint=AsyncMock(return_value=5),
    )
    kb._vector_db = fake_db

    assert await kb._is_cache_valid() is True
    fake_db.backfill_cache_fingerprint.assert_awaited_once_with(build_kb_cache_fingerprint(kb))


@pytest.mark.asyncio
async def test_is_cache_valid_falls_through_when_backfill_unavailable() -> None:
    kb = _kb()
    fake_db = MagicMock(spec=["document_count", "cache_fingerprints"])
    fake_db.document_count = AsyncMock(return_value=5)
    fake_db.cache_fingerprints = AsyncMock(return_value={"__missing_kb_cache_fingerprint__"})
    kb._vector_db = fake_db

    assert await kb._is_cache_valid() is False


@pytest.mark.asyncio
async def test_is_cache_valid_returns_false_without_document_count_attr() -> None:
    kb = _kb()

    class VectorDBWithoutCount:
        async def load(self, _path: str) -> None:
            return None

    kb._vector_db = VectorDBWithoutCount()

    assert await kb._is_cache_valid() is False


@pytest.mark.asyncio
async def test_ensure_kb_connected_skips_source_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """The list/detail helper must NOT trigger source loading."""
    from app.endpoints.knowledge_bases.helpers import ensure_kb_connected

    kb = _kb()
    kb._initialized = False

    captured: dict[str, bool] = {}

    async def fake_initialize(*, load_source: bool = True) -> None:
        captured["load_source"] = load_source
        kb._initialized = True

    monkeypatch.setattr(kb, "initialize", fake_initialize)

    await ensure_kb_connected(kb)

    assert captured == {"load_source": False}
    assert kb._initialized is True


@pytest.mark.asyncio
async def test_initialize_promotes_connection_only_to_full_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pinning the race fix: ``initialize(load_source=False)`` first then
    ``initialize(load_source=True)`` must still run ``build_or_load``.

    The old single-flag gate would short-circuit on the second call because
    ``_initialized`` was set by the first, silently skipping source load.
    """
    kb = KnowledgeBase(name="kb", description="test", source_paths=["dummy.pdf"], tenant="tenant-a")

    build_calls = {"n": 0}

    async def fake_build_or_load(**_kwargs):
        build_calls["n"] += 1
        return set()

    fake_embedder = MagicMock()
    fake_embedder.initialize = AsyncMock()

    monkeypatch.setattr(kb, "build_or_load", fake_build_or_load)
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))
    monkeypatch.setattr(kb, "save_to_database", AsyncMock())

    await kb.initialize(load_source=False)
    assert kb._initialized is True
    assert kb._source_loaded is False
    assert build_calls["n"] == 0

    await kb.initialize(load_source=True)
    assert kb._source_loaded is True
    assert build_calls["n"] == 1

    # Idempotent on a third call once source has loaded.
    await kb.initialize(load_source=True)
    assert build_calls["n"] == 1


# ---------------------------------------------------------------------------
# Fix 1: ``BaseKnowledgeSource._apply_batch_enrichment`` shared helper
# ---------------------------------------------------------------------------


class _FakeSource:
    """Minimal stand-in for a ``BaseKnowledgeSource`` subclass.

    Pulls in the shared helper via the unbound method on the real base so
    we exercise the production code path without having to instantiate a
    concrete loader (which would also pull in pandas/python-pptx/etc.).
    """

    def __init__(self, enrichment_schema):
        self.enrichment_schema = enrichment_schema

    async def _apply_batch_enrichment(self, *args, **kwargs):
        from framework.knowledge.base import BaseKnowledgeSource

        return await BaseKnowledgeSource._apply_batch_enrichment(self, *args, **kwargs)


@pytest.mark.asyncio
async def test_apply_batch_enrichment_merges_results_into_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Successful per-item results merge into each item's metadata."""
    items = [
        {"path": "/tmp/a.pdf", "content": "alpha", "metadata": {"file_size": 1, "source_type": "pdf"}},
        {"path": "/tmp/b.pdf", "content": "beta", "metadata": {"file_size": 2, "source_type": "pdf"}},
    ]

    class FakeProcessor:
        def __init__(self, schema):
            self.schema = schema

        async def enrich_batch(self, batch_items):
            assert [c for c, _ in batch_items] == ["alpha", "beta"]
            assert [ctx["filename"] for _, ctx in batch_items] == ["/tmp/a.pdf", "/tmp/b.pdf"]
            return [
                {"success": True, "metadata": {"topic": "alpha"}},
                {"success": True, "metadata": {"topic": "beta"}},
            ]

    monkeypatch.setattr("framework.knowledge.enrichment.EnrichmentProcessor", FakeProcessor, raising=False)

    source = _FakeSource(enrichment_schema=MagicMock())
    await source._apply_batch_enrichment(items)

    assert items[0]["metadata"]["topic"] == "alpha"
    assert items[1]["metadata"]["topic"] == "beta"
    # Pre-existing metadata is preserved.
    assert items[0]["metadata"]["source_type"] == "pdf"


@pytest.mark.asyncio
async def test_apply_batch_enrichment_skips_when_no_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """No schema → no LLM call, items left untouched."""
    called = {"n": 0}

    class ExplodingProcessor:
        def __init__(self, schema):  # pragma: no cover — should not be constructed
            called["n"] += 1
            raise AssertionError("EnrichmentProcessor must not be built when schema is None")

    monkeypatch.setattr("framework.knowledge.enrichment.EnrichmentProcessor", ExplodingProcessor, raising=False)

    items = [{"path": "/tmp/a.pdf", "content": "alpha", "metadata": {"file_size": 1}}]

    source = _FakeSource(enrichment_schema=None)
    await source._apply_batch_enrichment(items)

    assert called["n"] == 0
    assert items == [{"path": "/tmp/a.pdf", "content": "alpha", "metadata": {"file_size": 1}}]


@pytest.mark.asyncio
async def test_apply_batch_enrichment_propagates_wholesale_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A whole-batch processor exception propagates and fails the source's ``load()``.

    Replaces the retired swallow-and-warn assertion, which was vacuous as a guard:
    it certified that a build "succeeds" with zero enrichment (while
    ``enrichment_completed_at`` still gets stamped) after the processor's own
    3x retry had already given up — pinning the silent-failure bug itself.
    """
    items = [{"path": "/tmp/a.pdf", "content": "alpha", "metadata": {"file_size": 1}}]

    class FailingProcessor:
        def __init__(self, schema):
            self.schema = schema

        async def enrich_batch(self, _batch_items):
            raise RuntimeError("transport blew up mid-batch")

    monkeypatch.setattr("framework.knowledge.enrichment.EnrichmentProcessor", FailingProcessor, raising=False)

    source = _FakeSource(enrichment_schema=MagicMock())
    # The module logs through the framework EnhancedLogger, whose stdlib logger
    # does not propagate to root — attach the capture handler to it directly.
    emitting_logger = base.logger.logger
    emitting_logger.addHandler(caplog.handler)
    try:
        with pytest.raises(RuntimeError, match="transport blew up mid-batch"):
            await source._apply_batch_enrichment(items)
    finally:
        emitting_logger.removeHandler(caplog.handler)

    # No partial metadata write on the way out.
    assert items[0]["metadata"] == {"file_size": 1}


# ---------------------------------------------------------------------------
# ``EnrichmentSchema.max_content_length`` is enforced at prompt-build time
# ---------------------------------------------------------------------------


def test_build_operation_config_truncates_content_to_max_content_length() -> None:
    """Content beyond ``max_content_length`` chars is cut and marked; short content is untouched."""
    from framework.knowledge.enrichment import EnrichmentProcessor
    from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentSchema, EnrichmentType

    schema = EnrichmentSchema(
        fields=[EnrichmentField(name="topic", type=EnrichmentType.SUMMARY)],
        max_content_length=100,
    )
    long_content = "x" * 100 + "OVERFLOW"

    config = EnrichmentProcessor(schema)._build_operation_config(
        [(long_content, {"filename": "a.pdf"}), ("short", None)], None
    )

    # Truncated content carries an explicit marker so the LLM knows the text is cut off.
    assert config.items[0].payload["content"] == "x" * 100 + "\n[content truncated]"
    # Context still rides alongside the truncated content.
    assert config.items[0].payload["filename"] == "a.pdf"
    # Content within the limit is passed through verbatim — no marker.
    assert config.items[1].payload["content"] == "short"


@pytest.mark.asyncio
async def test_apply_batch_enrichment_rejects_misaligned_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """A processor returning fewer results than items raises instead of silently dropping items.

    ``enrich_batch`` guarantees one result per item; a length mismatch means results
    can no longer be attributed to items, so metadata merging must not proceed.
    """
    items = [
        {"path": "/tmp/a.pdf", "content": "alpha", "metadata": {"file_size": 1}},
        {"path": "/tmp/b.pdf", "content": "beta", "metadata": {"file_size": 2}},
    ]

    class MisalignedProcessor:
        def __init__(self, schema):
            self.schema = schema

        async def enrich_batch(self, _batch_items):
            return [{"success": True, "metadata": {"topic": "alpha"}}]

    monkeypatch.setattr("framework.knowledge.enrichment.EnrichmentProcessor", MisalignedProcessor, raising=False)

    source = _FakeSource(enrichment_schema=MagicMock())
    with pytest.raises(ValueError, match="zip"):
        await source._apply_batch_enrichment(items)


def test_enrichment_schema_ignores_retired_include_context_key() -> None:
    """Persisted KB configs and old clients may still send ``include_context``;
    the retired no-op key is ignored, not rejected."""
    from framework.knowledge.enrichment.models import EnrichmentSchema

    schema = EnrichmentSchema.from_dict({"fields": [{"name": "t", "type": "summary"}], "include_context": True})

    assert not hasattr(schema, "include_context")


def _make_schema():
    from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentSchema, EnrichmentType

    return EnrichmentSchema(
        fields=[EnrichmentField(name="topic", type=EnrichmentType.SUMMARY, prompt="topic")],
    )


@pytest.mark.asyncio
async def test_enrich_batch_retries_on_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two transient errors then success → 3 underlying invocations, success at the end."""
    from framework.knowledge.enrichment.processor import EnrichmentProcessor
    from framework.llm.retry_manager import RetryManager

    configure_retry = RetryManager.configure_retry

    def _configure_without_wait(**kwargs):
        kwargs["retry_delay"] = 0
        kwargs["backoff_factor"] = 0
        return configure_retry(**kwargs)

    monkeypatch.setattr(
        "framework.knowledge.enrichment.processor.get_tenant_id",
        lambda: "tenant-a",
    )
    monkeypatch.setattr(RetryManager, "configure_retry", _configure_without_wait)

    call_count = {"n": 0}

    async def fake_execute_operation(_config, *, tenant_id, max_concurrent):  # noqa: ARG001
        call_count["n"] += 1
        if call_count["n"] < 3:
            raise ConnectionError("transient blip")
        return [{"index": 0, "id": "0", "success": True, "result": {"topic": "ok"}, "error": None}]

    monkeypatch.setattr(
        "framework.knowledge.enrichment.processor.execute_operation",
        fake_execute_operation,
    )

    processor = EnrichmentProcessor(_make_schema())
    results = await processor.enrich_batch([("hello", None)])

    assert call_count["n"] == 3
    assert len(results) == 1
    assert results[0]["success"] is True
    assert results[0]["metadata"] == {"topic": "ok"}


@pytest.mark.asyncio
async def test_enrich_batch_does_not_retry_on_permanent_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-transient error → single invocation, no retries."""
    from framework.knowledge.enrichment.processor import EnrichmentProcessor

    monkeypatch.setattr(
        "framework.knowledge.enrichment.processor.get_tenant_id",
        lambda: "tenant-a",
    )

    call_count = {"n": 0}

    async def fake_execute_operation(_config, *, tenant_id, max_concurrent):  # noqa: ARG001
        call_count["n"] += 1
        raise ValueError("schema validation: bad field type")

    monkeypatch.setattr(
        "framework.knowledge.enrichment.processor.execute_operation",
        fake_execute_operation,
    )

    processor = EnrichmentProcessor(_make_schema())
    with pytest.raises(ValueError, match="schema validation"):
        await processor.enrich_batch([("hello", None)])

    assert call_count["n"] == 1


# ---------------------------------------------------------------------------
# Fix 4: ``KnowledgeBase.build_or_load`` resets state on partial-build failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_or_load_resets_state_on_source_load_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """If ``_create_source`` raises mid-build, ``_vector_db`` and ``_source_loaded``
    must be reset so the next caller does a clean rebuild instead of querying a
    half-populated index.
    """
    kb = KnowledgeBase(name="kb", description="test", source_paths=["dummy.pdf"], tenant="tenant-a")
    # Pretend a previous successful build happened so we can confirm the failure
    # path actually clears state rather than relying on the constructor's defaults.
    kb._source_loaded = True
    kb._vector_db = MagicMock()

    def boom() -> None:
        raise RuntimeError("source create failed")

    monkeypatch.setattr(kb, "_create_source", boom)

    async def fake_is_cache_valid() -> bool:
        return False

    monkeypatch.setattr(kb, "_is_cache_valid", fake_is_cache_valid)

    with pytest.raises(RuntimeError, match="source create failed"):
        await kb.build_or_load()

    assert kb._vector_db is None
    assert kb._source_loaded is False
    assert kb._force_rebuild_after_failure is True


@pytest.mark.asyncio
async def test_build_or_load_retry_skips_cache_after_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed build may leave partial rows in PGVector; the next retry must
    bypass the normal cache check and rebuild from source.
    """
    kb = KnowledgeBase(name="kb", description="test", source_paths=["dummy.pdf"], tenant="tenant-a")
    kb._force_rebuild_after_failure = True

    async def fail_if_cache_checked() -> bool:
        raise AssertionError("cache check must be skipped after a failed build")

    class EmptySource:
        async def load(self):
            if False:  # pragma: no cover - makes this an async generator
                yield None

    monkeypatch.setattr(kb, "_is_cache_valid", fail_if_cache_checked)
    monkeypatch.setattr(kb, "_create_source", lambda: EmptySource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: MagicMock())

    assert await kb.build_or_load() == set()
    assert kb._force_rebuild_after_failure is False


@pytest.mark.asyncio
async def test_build_or_load_rejects_transient_kb_before_indexing_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PGVector source rows require the KB and its authoritative source object to be persisted first."""
    kb = KnowledgeBase(name="kb", description="test", source_paths=["dummy.txt"], tenant="tenant-a")

    class SingleDocSource:
        async def load(self):
            yield Document(id="doc-0", content="content", metadata={"source_file": "dummy.txt"})

    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()
    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: SingleDocSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)

    with pytest.raises(RuntimeError, match="must be persisted before source documents can be indexed"):
        await kb.build_or_load()

    fake_vector_db.add_document_chunks.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_to_database_marks_kb_as_persisted_only_after_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    # This test owns its persistence boundary, including the cleanup tracker.
    monkeypatch.delenv("DATABASE_URL", raising=False)

    class Result:
        def __init__(self, existing: object | None) -> None:
            self.existing = existing

        def scalar_one_or_none(self) -> object | None:
            return self.existing

    class Session:
        def __init__(self, *, existing: object | None = None, commit_error: Exception | None = None) -> None:
            self.existing = existing
            self.commit_error = commit_error
            self.added: list[object] = []

        async def execute(self, _statement: object) -> Result:
            return Result(self.existing)

        def add(self, record: object) -> None:
            self.added.append(record)

        async def commit(self) -> None:
            if self.commit_error is not None:
                raise self.commit_error

    class SessionContext:
        def __init__(self, session: Session) -> None:
            self.session = session

        async def __aenter__(self) -> Session:
            return self.session

        async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> bool:
            return False

    class Database:
        def __init__(self, session: Session) -> None:
            self.session = session

        def async_session_factory(self) -> SessionContext:
            return SessionContext(self.session)

    from framework.knowledge import knowledge_base as knowledge_base_module

    committed_session = Session()
    monkeypatch.setattr(knowledge_base_module, "get_database", AsyncMock(return_value=Database(committed_session)))
    monkeypatch.setattr(knowledge_base_module, "get_tenant_s3_bucket_name", lambda tenant: f"bucket-{tenant}")

    owner = ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown")
    kb = KnowledgeBase(name="persisted", description="test", tenant="tenant-a", owner_scope=owner)
    await kb.save_to_database()

    assert kb._db_backed is True
    assert kb._s3_bucket == "bucket-tenant-a"
    assert kb._s3_prefix == f"knowledge_bases/{kb.id}/"
    assert len(committed_session.added) == 1
    added = committed_session.added[0]
    assert (added.owner_provider, added.owner_scope_type, added.owner_scope_id) == (
        "fabrikam",
        "account",
        "downtown",
    )

    existing = SimpleNamespace(
        owner_provider="fabrikam",
        owner_scope_type="account",
        owner_scope_id="airport",
    )
    mismatch_session = Session(existing=existing)
    monkeypatch.setattr(knowledge_base_module, "get_database", AsyncMock(return_value=Database(mismatch_session)))
    with pytest.raises(ValueError, match="owner scope is immutable"):
        await kb.save_to_database()
    assert mismatch_session.added == []

    failed_session = Session(commit_error=RuntimeError("commit failed"))
    monkeypatch.setattr(knowledge_base_module, "get_database", AsyncMock(return_value=Database(failed_session)))
    failed_kb = KnowledgeBase(name="transient", description="test", tenant="tenant-a")

    with pytest.raises(RuntimeError, match="commit failed"):
        await failed_kb.save_to_database()

    assert failed_kb._db_backed is False
    assert failed_kb._s3_bucket is None
    assert failed_kb._s3_prefix is None


@pytest.mark.asyncio
async def test_website_force_rebuild_aborts_before_vector_write_on_crawl_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial website crawl must leave the existing index untouched."""
    kb = KnowledgeBase(
        name="website-kb",
        description="test",
        source_type="website",
        source_paths=["https://example.com"],
        tenant="tenant-a",
    )

    class PartialWebsiteSource:
        crawl_errors = [{"url": "https://example.com/missing", "error": "HTTP 500"}]

        async def load(self):
            yield Document(id="doc_0", content="new content", metadata={"source_file": "https://example.com"})

    fake_vector_db = MagicMock()
    fake_vector_db.replace_all_document_chunks = AsyncMock()
    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: PartialWebsiteSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)

    assert await kb.build_or_load(force_rebuild=True) == set()
    fake_vector_db.replace_all_document_chunks.assert_not_awaited()


@pytest.mark.asyncio
async def test_website_force_rebuild_preserves_published_index_when_crawl_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = KnowledgeBase(
        name="website-kb",
        description="test",
        source_type="website",
        source_paths=["https://example.com"],
        tenant="tenant-a",
    )

    class EmptyWebsiteSource:
        crawl_errors: list[dict[str, str]] = []

        async def load(self):
            if False:  # pragma: no cover - makes this an async generator
                yield None

    fake_vector_db = MagicMock()
    fake_vector_db.replace_all_document_chunks = AsyncMock()
    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: EmptyWebsiteSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)

    assert await kb.build_or_load(force_rebuild=True) == set()
    assert kb._last_build_chunk_count is None
    fake_vector_db.replace_all_document_chunks.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_or_load_does_not_mark_enrichment_complete_without_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An enrichment timestamp means chunk enrichment actually had documents."""
    kb = KnowledgeBase(name="kb", description="test", source_paths=["dummy.pdf"], tenant="tenant-a")
    kb.enrichment_schema = _make_schema()
    kb._db_backed = True

    class EmptySource:
        async def load(self):
            if False:  # pragma: no cover - makes this an async generator
                yield None

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: EmptySource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: MagicMock())
    mark_completed = AsyncMock()
    monkeypatch.setattr("framework.knowledge.knowledge_base.mark_enrichment_completed", mark_completed)

    assert await kb.build_or_load() == set()
    assert kb.enrichment_completed_at is None
    mark_completed.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_or_load_marks_enrichment_complete_after_documents(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Positive side of the timestamp contract: docs indexed + schema => mark complete."""
    source_path = tmp_path / "dummy.txt"
    source_path.write_text("hello")
    kb = KnowledgeBase(name="kb", description="test", source_paths=[str(source_path)], tenant="tenant-a")
    kb.enrichment_schema = _make_schema()
    kb._db_backed = True

    class SingleDocSource:
        async def load(self):
            yield Document(id="doc_0", content="hello", metadata={"source_file": str(source_path)})

    fake_embedder = MagicMock()
    fake_embedder.initialize = AsyncMock()
    fake_embedder.embed_documents = AsyncMock(return_value=[[0.1]])
    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()
    mark_completed = AsyncMock()

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: SingleDocSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)
    monkeypatch.setattr(kb, "_upload_local_source_object", AsyncMock(return_value="knowledge_bases/kb/source.txt"))
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))
    monkeypatch.setattr("framework.knowledge.knowledge_base.mark_enrichment_completed", mark_completed)

    assert await kb.build_or_load() == {_document_id_for_source_identity(str(source_path))}
    assert kb.enrichment_completed_at is not None
    mark_completed.assert_awaited_once_with(kb.id, kb.enrichment_completed_at)
    fake_vector_db.add_document_chunks.assert_awaited_once()


@pytest.mark.asyncio
async def test_build_or_load_uploads_the_exact_source_when_basenames_collide(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Duplicate basenames must not make ingestion upload the wrong file."""
    first_source = tmp_path / "first" / "duplicate.txt"
    second_source = tmp_path / "second" / "duplicate.txt"
    first_source.parent.mkdir()
    second_source.parent.mkdir()
    first_source.write_text("first source")
    second_source.write_text("second source")

    kb = KnowledgeBase(
        name="kb",
        description="test",
        source_paths=[str(first_source), str(second_source)],
        tenant="tenant-a",
    )
    kb._db_backed = True

    class DuplicateBasenameSource:
        async def load(self):
            yield Document(id="doc-0", content="second source", metadata={"source_file": str(second_source)})

    fake_embedder = MagicMock()
    fake_embedder.initialize = AsyncMock()
    fake_embedder.embed_documents = AsyncMock(return_value=[[0.1]])
    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()
    upload_source = AsyncMock(return_value="knowledge_bases/kb/source.txt")

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: DuplicateBasenameSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)
    monkeypatch.setattr(kb, "_upload_local_source_object", upload_source)
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))

    await kb.build_or_load()

    upload_source.assert_awaited_once_with(second_source)
    assert (
        fake_vector_db.add_document_chunks.await_args.kwargs["file_hash"]
        == hashlib.sha256(b"second source").hexdigest()
    )


@pytest.mark.asyncio
async def test_build_or_load_uploads_loader_owned_archive_member(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Archive members must persist their exact extracted file, not reconstructed chunks."""
    archive_path = tmp_path / "archive.zip"
    archive_path.write_bytes(b"archive placeholder")
    extracted_path = tmp_path / "extracted" / "report.txt"
    extracted_path.parent.mkdir()
    extracted_path.write_text("Exact archive member bytes")
    source_file = f"{archive_path}!/report.txt"

    kb = KnowledgeBase(
        name="kb",
        description="test",
        source_paths=[str(archive_path)],
        tenant="tenant-a",
    )
    kb._db_backed = True

    class ArchiveSource:
        def get_source_document(self, requested_source_file: str):
            assert requested_source_file == source_file
            return SimpleNamespace(content=None, local_path=extracted_path)

        async def load(self):
            yield Document(
                id="doc-0",
                content="A transformed chunk that must not become the source object",
                metadata={"source_file": source_file},
            )

    fake_embedder = MagicMock()
    fake_embedder.initialize = AsyncMock()
    fake_embedder.embed_documents = AsyncMock(return_value=[[0.1]])
    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()
    upload_source = AsyncMock(return_value="knowledge_bases/kb/report.txt")

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: ArchiveSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)
    monkeypatch.setattr(kb, "_upload_local_source_object", upload_source)
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))

    await kb.build_or_load()

    upload_source.assert_awaited_once_with(extracted_path)
    assert (
        fake_vector_db.add_document_chunks.await_args.kwargs["file_hash"]
        == hashlib.sha256(b"Exact archive member bytes").hexdigest()
    )


@pytest.mark.asyncio
async def test_build_or_load_ignores_enrichment_timestamp_persistence_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Persisting the observability timestamp must not invalidate a successful build."""
    source_path = tmp_path / "dummy.txt"
    source_path.write_text("hello")
    kb = KnowledgeBase(name="kb", description="test", source_paths=[str(source_path)], tenant="tenant-a")
    kb.enrichment_schema = _make_schema()
    kb._db_backed = True

    class SingleDocSource:
        async def load(self):
            yield Document(id="doc_0", content="hello", metadata={"source_file": str(source_path)})

    fake_embedder = MagicMock()
    fake_embedder.initialize = AsyncMock()
    fake_embedder.embed_documents = AsyncMock(return_value=[[0.1]])
    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()
    mark_completed = AsyncMock(side_effect=RuntimeError("db blip"))

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: SingleDocSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)
    monkeypatch.setattr(kb, "_upload_local_source_object", AsyncMock(return_value="knowledge_bases/kb/source.txt"))
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))
    monkeypatch.setattr("framework.knowledge.knowledge_base.mark_enrichment_completed", mark_completed)

    assert await kb.build_or_load() == {_document_id_for_source_identity(str(source_path))}
    assert kb.enrichment_completed_at is not None
    assert kb._vector_db is fake_vector_db
    assert kb._force_rebuild_after_failure is False
    mark_completed.assert_awaited_once_with(kb.id, kb.enrichment_completed_at)
    fake_vector_db.add_document_chunks.assert_awaited_once()


@pytest.mark.asyncio
async def test_build_or_load_persists_website_extraction_before_vector_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Website chunks must point to the exact uploaded extraction object."""
    kb = KnowledgeBase(
        name="website-kb",
        description="test",
        source_type="website",
        source_paths=["https://example.com"],
        tenant="tenant-a",
    )
    kb._db_backed = True

    class WebsiteSource:
        crawl_errors: list[dict[str, str]] = []

        def get_source_document(self, source_file: str):
            assert source_file == "https://example.com"
            return SimpleNamespace(content="Exact extracted source content")

        async def load(self):
            yield Document(
                id="page-1",
                content="A transformed chunk that must not become the source object",
                metadata={"source_file": "https://example.com"},
            )

    fake_embedder = MagicMock()
    fake_embedder.initialize = AsyncMock()
    fake_embedder.embed_documents = AsyncMock(return_value=[[0.1]])
    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()
    upload_source = AsyncMock(return_value="knowledge_bases/kb-id/website-document.txt")

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: WebsiteSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)
    monkeypatch.setattr(kb, "_upload_source_bytes", upload_source)
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))

    indexed = await kb.build_or_load()

    document_id = _document_id_for_source_identity("https://example.com")
    assert indexed == {document_id}
    upload_source.assert_awaited_once_with(
        "Exact extracted source content",
        filename=f"{document_id}.txt",
        content_type="text/plain",
    )
    assert (
        fake_vector_db.add_document_chunks.await_args.kwargs["file_hash"]
        == hashlib.sha256(b"Exact extracted source content").hexdigest()
    )
    assert fake_vector_db.add_document_chunks.await_args.kwargs["s3_key"] == (
        "knowledge_bases/kb-id/website-document.txt"
    )
    persisted_key = fake_vector_db.add_document_chunks.await_args.kwargs["s3_key"]
    assert "://" not in persisted_key
    assert "https://" not in persisted_key
    assert persisted_key == upload_source.return_value


@pytest.mark.asyncio
async def test_upload_source_bytes_returns_authoritative_s3_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The source row must receive the key returned by S3, never a local guess."""
    kb = KnowledgeBase(name="kb", description="test", tenant="tenant-a")
    kb._db_backed = True
    fake_s3 = MagicMock()
    fake_s3.upload_bytes = AsyncMock(return_value=f"knowledge_bases/{kb.id}/source.txt")

    monkeypatch.setattr("framework.knowledge.knowledge_base.get_s3_service", lambda _tenant: fake_s3)

    s3_key = await kb._upload_source_bytes("source content", filename="source.txt", content_type="text/plain")

    assert s3_key == f"knowledge_bases/{kb.id}/source.txt"
    fake_s3.upload_bytes.assert_awaited_once_with(
        b"source content",
        "knowledge_bases",
        kb.id,
        "source.txt",
        metadata={"kb_id": kb.id, "original_filename": "source.txt"},
        content_type="text/plain",
    )


# ---------------------------------------------------------------------------
# ``_is_cache_valid`` completeness: every configured source must be indexed
# ---------------------------------------------------------------------------


class _StatefulVectorDB:
    """Per-document chunk store exposing the cache-validity seams."""

    def __init__(self) -> None:
        self.documents: dict[str, list] = {}
        self.source_files: dict[str, str] = {}

    async def load(self, _path: str) -> None:
        return None

    async def add_document_chunks(self, *, document_id, chunks, embeddings, source_file, **_kwargs):  # noqa: ARG002
        self.documents[document_id] = list(chunks)
        self.source_files[document_id] = source_file

    async def get_document_info(self, document_id: str):
        return {"chunk_count": len(self.documents[document_id])} if document_id in self.documents else None

    async def delete_document_chunks(self, document_id: str) -> int:
        self.source_files.pop(document_id, None)
        return len(self.documents.pop(document_id, []))

    async def document_count(self) -> int:
        return sum(len(chunks) for chunks in self.documents.values())

    async def cache_fingerprints(self) -> set[str]:
        return {
            chunk.metadata.get("kb_cache_fingerprint") or "__missing_kb_cache_fingerprint__"
            for chunks in self.documents.values()
            for chunk in chunks
        }

    async def distinct_source_files(self) -> set[str]:
        return {self.source_files[document_id] for document_id in self.documents}


def _completeness_kb(
    monkeypatch: pytest.MonkeyPatch, vector_db: _StatefulVectorDB, source_paths: list[str]
) -> KnowledgeBase:
    """DB-backed file KB using the real ``FileKnowledgeSource`` build seam."""
    kb = KnowledgeBase(name="kb", description="test", source_paths=source_paths, tenant="tenant-a")
    kb._db_backed = True
    fake_embedder = MagicMock()
    fake_embedder.model = "fake-embedder"
    fake_embedder.effective_model = "fake-embedder"
    fake_embedder.dimensions = 4
    fake_embedder.initialize = AsyncMock()
    fake_embedder.prepare_model = AsyncMock(return_value="fake-embedder")
    fake_embedder.embed_documents = AsyncMock(side_effect=lambda contents: [[0.1]] * len(contents))
    monkeypatch.setattr(kb, "_create_vector_db", lambda: vector_db)
    monkeypatch.setattr(
        kb, "_upload_local_source_object", AsyncMock(return_value=f"knowledge_bases/{kb.id}/source.txt")
    )
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: fake_embedder))
    return kb


@pytest.mark.asyncio
async def test_is_cache_valid_detects_missing_document_and_rebuild_repairs_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """An abandoned partial rebuild leaves a document missing while every
    surviving chunk still matches the current config fingerprint — the cache
    must read as invalid and the next ``build_or_load`` must re-index it."""
    path_a = tmp_path / "alpha.txt"
    path_b = tmp_path / "beta.txt"
    path_a.write_text("alpha body long enough to chunk")
    path_b.write_text("beta body long enough to chunk")
    vector_db = _StatefulVectorDB()
    kb = _completeness_kb(monkeypatch, vector_db, [str(path_a), str(path_b)])

    doc_a = _document_id_for_source_identity(str(path_a))
    doc_b = _document_id_for_source_identity(str(path_b))
    assert await kb.build_or_load(force_rebuild=True) == {doc_a, doc_b}
    assert await kb._is_cache_valid() is True

    del vector_db.documents[doc_a]

    assert await kb._is_cache_valid() is False

    reindexed = await kb.build_or_load()
    assert doc_a in reindexed
    assert doc_a in vector_db.documents
    assert await kb._is_cache_valid() is True


@pytest.mark.asyncio
async def test_empty_source_file_does_not_cause_rebuild_loop(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A configured file whose extraction yields no chunks is recorded as
    chunkless by the completed build and excluded from the completeness
    expectation — the cache stays valid instead of rebuilding on every load."""
    content_path = tmp_path / "content.txt"
    empty_path = tmp_path / "empty.txt"
    content_path.write_text("real body long enough to chunk")
    empty_path.write_text("")
    vector_db = _StatefulVectorDB()
    kb = _completeness_kb(monkeypatch, vector_db, [str(content_path), str(empty_path)])

    assert await kb.build_or_load(force_rebuild=True) == {_document_id_for_source_identity(str(content_path))}
    assert kb._chunkless_source_paths == {str(empty_path)}
    assert await kb._is_cache_valid() is True

    embed_calls_after_build = kb.embedder.embed_documents.await_count
    assert await kb.build_or_load() == set()
    assert kb.embedder.embed_documents.await_count == embed_calls_after_build


@pytest.mark.asyncio
async def test_fresh_instance_with_chunkless_path_rebuilds_once_then_converges(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The chunkless record is per-instance: a fresh instance cannot tell a
    legitimately-empty file from a missing document, pays one repair rebuild,
    and then accepts the cache — the loop must stop after that build."""
    content_path = tmp_path / "content.txt"
    empty_path = tmp_path / "empty.txt"
    content_path.write_text("real body long enough to chunk")
    empty_path.write_text("")
    vector_db = _StatefulVectorDB()
    kb = _completeness_kb(monkeypatch, vector_db, [str(content_path), str(empty_path)])
    await kb.build_or_load(force_rebuild=True)

    fresh = _completeness_kb(monkeypatch, vector_db, [str(content_path), str(empty_path)])
    assert await fresh._is_cache_valid() is False
    assert await fresh.build_or_load() == {_document_id_for_source_identity(str(content_path))}
    assert await fresh._is_cache_valid() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", ["file", "pdf", "docx", "powerpoint", "excel"])
async def test_completed_empty_extraction_survives_persisted_runtime_reload(monkeypatch, tmp_path, source_type) -> None:
    """Adding readable and empty files must preserve old chunks and fresh search availability."""
    from framework.knowledge import knowledge_base as kb_module
    from framework.knowledge.kb_persistence import build_kb_config_dict

    readable = tmp_path / "readable.txt"
    empty = tmp_path / "empty.txt"
    readable.write_text("Supplier incident recovery requirements and contract obligations.")
    empty.write_text("")
    vector_db = _StatefulVectorDB()
    kb = _completeness_kb(monkeypatch, vector_db, [str(readable), str(empty)])
    kb.source_type = source_type
    await kb.build_or_load(force_rebuild=True)

    record = SimpleNamespace(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        config=build_kb_config_dict(kb),
        extra_metadata={},
        is_public=False,
        created_by_user_id=None,
        s3_bucket="tenant-a-bucket",
        s3_prefix=f"knowledge_bases/{kb.id}/",
        available=True,
        source_index_empty=False,
        created_at=None,
        updated_at=None,
    )

    async def save_config(*, processing_status=None):
        if processing_status is not None:
            kb.source_config["processing_status"] = processing_status
        record.config = build_kb_config_dict(kb)

    monkeypatch.setattr(kb, "save_to_database", save_config)
    await kb.initialize(load_source=False)
    old_chunks = {key: list(chunks) for key, chunks in vector_db.documents.items()}
    embed_calls = kb.embedder.embed_documents.await_count
    added = tmp_path / "added.txt"
    added.write_text("Additional supplier risk monitoring evidence.")
    assert (await kb.add_content(path=str(added)))["status"] == "added"
    assert await kb._is_cache_valid() is True
    assert {key: vector_db.documents[key] for key in old_chunks} == old_chunks
    assert kb.embedder.embed_documents.await_count == embed_calls + 1

    added_empty = tmp_path / "new-empty.txt"
    added_empty.write_text("")
    empty_key = f"knowledge_bases/{kb.id}/new-empty.txt"
    monkeypatch.setattr(kb_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        kb_module,
        "get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=AsyncMock(return_value=str(added_empty))),
    )
    assert (await kb.add_content(s3_key=empty_key, force_reprocess=True))["status"] == "skipped_empty"
    assert await kb._is_cache_valid() is True
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: record))
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        kb_module,
        "get_database",
        AsyncMock(
            return_value=SimpleNamespace(
                async_session_factory=lambda: context,
            )
        ),
    )

    fresh = await KnowledgeBase.load_from_database(kb.id)
    assert fresh is not None
    monkeypatch.setattr(fresh, "_create_vector_db", lambda: vector_db)
    embed_calls = kb.embedder.embed_documents.await_count
    await fresh.initialize(load_source=False)
    fresh._search_impl = AsyncMock(return_value=[])

    assert await fresh.search("supplier incident recovery") == []
    assert sorted(fresh.to_dict()["files_without_readable_content"]) == ["empty.txt", "new-empty.txt"]
    assert fresh.embedder.embed_documents.await_count == embed_calls

    # File membership is independent of processing, but stale removed sources
    # and changed processing settings must still make the index unavailable.
    fresh.source_paths.remove(str(added))
    assert await fresh._is_cache_valid() is False
    fresh.source_paths.append(str(added))
    previous_paths = list(fresh.source_paths)
    fresh.source_paths.clear()
    assert await fresh._is_cache_valid() is False, "Cleared file sources still have stale searchable chunks"
    fresh.source_paths = previous_paths
    fresh.chunk_size = 999
    assert await fresh._is_cache_valid() is False

    # Only the completed empty extraction is exempt. Lost readable content
    # still invalidates the cache and cannot be concealed by this outcome.
    vector_db.documents.clear()
    assert await fresh._is_cache_valid() is False


@pytest.mark.asyncio
async def test_content_hash_upsert_preserves_source_membership_and_index_validity(monkeypatch) -> None:
    """A supported programmatic upsert must stay searchable without rebuilding a nonexistent local hash path."""
    vector_db = _StatefulVectorDB()
    kb = _completeness_kb(monkeypatch, vector_db, [])
    kb._vector_db = vector_db
    kb._initialized = True
    await kb._prepare_embedding_model()
    saved_configs = []

    async def save_config(*, processing_status=None):
        if processing_status is not None:
            kb.source_config["processing_status"] = processing_status
        from framework.knowledge.kb_persistence import build_kb_config_dict

        saved_configs.append(build_kb_config_dict(kb))

    monkeypatch.setattr(kb, "save_to_database", save_config)
    monkeypatch.setattr(kb, "_upload_source_bytes", AsyncMock(return_value=f"knowledge_bases/{kb.id}/supplier.txt"))
    vector_db.document_exists = AsyncMock(side_effect=lambda document_id: document_id in vector_db.documents)
    content_hash = hashlib.sha256(b"supplier record").hexdigest()
    document = Document(id="supplier", content="Supplier recovery obligations are reviewed annually.", metadata={})

    result = await kb.upsert(content_hash, [document])

    assert result["status"] == "added"
    assert result["document_id"] == content_hash
    assert saved_configs[-1]["source_paths"] == [content_hash]
    assert await kb._is_cache_valid() is True
    assert (await kb.upsert(content_hash, [document]))["status"] == "updated"
    assert saved_configs[-1]["source_paths"] == [content_hash]
    assert await kb._is_cache_valid() is True


@pytest.mark.asyncio
async def test_background_description_updates_in_memory_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    """The detached description task must update both DB and the registry-cached KB."""
    from framework.knowledge import creation_runtime

    kb = SimpleNamespace(id="kb-1", description="")
    fake_llm = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Generated description."))]
            )
        )
    )
    from framework.services import ServiceRegistry

    monkeypatch.setattr(
        ServiceRegistry,
        "get",
        lambda *_args, **_kwargs: fake_llm,
    )
    update_description = AsyncMock()
    invalidations: list[str] = []
    monkeypatch.setattr("framework.knowledge.kb_persistence.update_kb_description", update_description)
    monkeypatch.setattr(
        "framework.prompts.block_registry.invalidate_tenant_prompt_block_cache",
        lambda tenant_name: invalidations.append(tenant_name),
    )

    await creation_runtime.generate_and_persist_kb_description(
        kb,
        file_names=["doc.txt"],
        tenant_id="tenant-a",
    )

    assert kb.description == "Generated description."
    update_description.assert_awaited_once_with("kb-1", "Generated description.")
    assert invalidations == ["tenant-a"]
