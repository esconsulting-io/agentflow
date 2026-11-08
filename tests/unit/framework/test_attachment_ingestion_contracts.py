"""Contract tests for strict attachment ingestion/retrieval behavior."""

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import sys
import tracemalloc
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.attachments import ingestion as ingestion_module
from framework.attachments.policy import (
    ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION,
    MAX_ATTACHMENT_CONTEXT_TOKENS,
)
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.vision.types import MAX_IMAGE_SIZE

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_build_attachment_excerpt_normalizes_and_bounds_preview_text():
    text = "  Alpha\n\n beta\t" + ("gamma " * 100)

    excerpt, truncated = ingestion_module.build_attachment_excerpt(text)

    assert excerpt.startswith("Alpha beta gamma")
    assert len(excerpt) <= ingestion_module.ATTACHMENT_EXCERPT_MAX_CHARS
    assert excerpt.endswith("…")
    assert truncated is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Exactly at the bound is returned whole; one past it is cut.
        ("a" * 280, ("a" * 280, False)),
        ("a" * 281, ("a" * 279 + "…", True)),
        # A word longer than the bound is cut mid-word rather than dropped.
        ("x" * 100_000, ("x" * 279 + "…", True)),
        # A large whitespace run collapses; content past it is still reached.
        ("alpha" + " \n\t" * 50_000 + "omega", ("alpha omega", False)),
        (None, ("", False)),
    ],
)
def test_build_attachment_excerpt_is_exact_at_the_boundaries(text, expected):
    assert ingestion_module.build_attachment_excerpt(text) == expected


def test_build_attachment_excerpt_collapses_exactly_the_whitespace_str_split_does():
    """The excerpt walks words with a regex rather than ``str.split()``.

    That is only the same normalization if the pattern's notion of whitespace is
    ``str.isspace()`` for every code point — in both directions, so no separator
    is kept and no word character is treated as one.
    """
    divergent = [
        codepoint
        for codepoint in range(sys.maxunicode + 1)
        if (ingestion_module._EXCERPT_WORD.fullmatch(chr(codepoint)) is None) != chr(codepoint).isspace()
    ]

    assert divergent == []


def test_build_attachment_excerpt_walks_only_the_prefix_it_can_use():
    """Normalizing a whole preview builds one string per word: about eleven times
    its size in memory for ordinary text, to keep 280 characters of it."""
    text = "lorem ipsum dolor " * (20 * 1024 * 1024 // 18)  # 20 MB of ordinary words

    tracemalloc.start()
    try:
        excerpt, truncated = ingestion_module.build_attachment_excerpt(text)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert truncated is True
    assert excerpt.startswith("lorem ipsum dolor lorem")
    assert peak_bytes < 64 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [".txt", ".pptx"])
async def test_ingest_file_persists_the_bounded_excerpt_used_by_hover_reads(monkeypatch, tmp_path, suffix):
    from framework.services import slide_deck_jobs

    source_path = tmp_path / f"pricing{suffix}"
    source_path.write_text("Enterprise pricing and onboarding details. " * 20)
    stored_rows = []
    queued_decks = []

    async def enqueue(file_id, *, tenant, user_id):
        assert stored_rows[-1].metadata["processing_status"] == "ready"
        queued_decks.append((file_id, tenant, user_id))

    monkeypatch.setattr(slide_deck_jobs, "enqueue_slide_deck", enqueue)

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {
                "text": "Enterprise pricing and onboarding details. " * 20,
                "summary": "Pricing details",
                "content_preview_truncated": True,
            }

        async def parse_full(self, _file_path: str):
            return await self.parse(_file_path)

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return f"attachments/universal/conv-1/pricing{suffix}"

        async def delete_file(self, _key: str):
            raise AssertionError("successful persistence must not roll back S3")

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            stored_rows[-1].metadata = metadata
            return True

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 120

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename=f"pricing{suffix}",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert len(result["metadata"]["text_excerpt"]) <= ingestion_module.ATTACHMENT_EXCERPT_MAX_CHARS
    assert result["metadata"]["text_excerpt_truncated"] is True
    assert len(stored_rows) == 1
    assert stored_rows[0].metadata["text_excerpt"] == result["metadata"]["text_excerpt"]
    assert stored_rows[0].metadata["text_excerpt_truncated"] is True
    assert result["metadata"]["content_preview_truncated"] is True
    assert stored_rows[0].metadata["content_preview_truncated"] is True
    assert queued_decks == ([(result["file_id"], "tenant-a", "user-1")] if suffix == ".pptx" else [])


@pytest.mark.asyncio
async def test_ingest_file_keeps_large_parsed_content_ready_for_bounded_prompt_use(monkeypatch, tmp_path):
    source_path = tmp_path / "large.txt"
    source_path.write_text("large original")
    stored_rows = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "bounded parsed content", "summary": "Large document"}

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/universal/conv-1/large.txt"

        async def delete_file(self, _key: str):
            raise AssertionError("the durable original must remain after a context-limit outcome")

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            stored_rows[-1].metadata = metadata
            return True

    counted_text: list[str] = []

    async def _count_tokens(text: str, model: str | None = None):  # noqa: ARG001
        counted_text.append(text)
        return MAX_ATTACHMENT_CONTEXT_TOKENS + 1

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename="large.txt",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert result["metadata"]["processing_status"] == "ready"
    assert result["metadata"]["processing_error_code"] is None
    assert result["metadata"]["estimated_tokens"] == MAX_ATTACHMENT_CONTEXT_TOKENS + 1
    assert result["metadata"]["content_preview_truncated"] is True
    assert counted_text == ["bounded parsed content"]
    assert result["metadata"]["s3_key"] == "attachments/universal/conv-1/large.txt"
    assert len(stored_rows) == 1
    assert stored_rows[0].metadata["processing_status"] == "ready"
    assert stored_rows[0].metadata["content_preview_truncated"] is True
    assert result["content"]["text"] == "bounded parsed content"


@pytest.mark.asyncio
async def test_ingest_file_marks_large_image_unavailable_but_keeps_original(monkeypatch, tmp_path):
    source_path = tmp_path / "large.png"
    source_path.write_bytes(b"original")
    stored_rows = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "Image: large.png", "summary": "Image metadata"}

        async def parse_full(self, _file_path: str):
            return {"text": "Image: large.png", "summary": "Image metadata"}

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/large.png"

        async def delete_file(self, _key: str):
            raise AssertionError("the durable original must remain after a vision-limit outcome")

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            stored_rows[-1].metadata = metadata
            return True

    async def _get_database():
        return _FakeDb()

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 4

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module.os.path, "getsize", lambda _path: MAX_IMAGE_SIZE + 1)
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename="large.png",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert result["metadata"]["processing_status"] == "unavailable"
    assert result["metadata"]["processing_error_code"] == ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION
    assert "20MB vision limit" in result["metadata"]["processing_error"]
    assert result["metadata"]["estimated_tokens"] == 4
    assert stored_rows[0].metadata["processing_status"] == "unavailable"
    assert result["content"]["text"] == "Image: large.png"


@pytest.mark.asyncio
async def test_ingest_file_keeps_parsed_content_ready_when_token_counting_fails(monkeypatch, tmp_path):
    source_path = tmp_path / "tokenizer-outage.txt"
    source_path.write_text("original")
    stored_rows = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "parsed content", "summary": "Parsed"}

        async def parse_full(self, _file_path: str):
            return await self.parse(_file_path)

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/tokenizer-outage.txt"

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            stored_rows[-1].metadata = metadata
            return True

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        raise RuntimeError("Token counting failed for model 'gpt-5.4': tokenizer unavailable")

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename="tokenizer-outage.txt",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert result["metadata"]["processing_status"] == "ready"
    assert result["metadata"]["estimated_tokens"] == len("parsed content")
    assert result["content"]["text"] == "parsed content"


@pytest.mark.asyncio
async def test_ingest_file_marks_cancelled_processing_unavailable(monkeypatch, tmp_path):
    source_path = tmp_path / "cancelled.txt"
    source_path.write_text("original")
    stored_rows = []
    update_calls = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            raise asyncio.CancelledError

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/cancelled.txt"

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            update_calls.append(metadata)
            stored_rows[-1].metadata = metadata
            return True

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    with pytest.raises(asyncio.CancelledError):
        await ingestion_module.ingest_file(
            file_path=str(source_path),
            original_filename="cancelled.txt",
            agent_id="universal",
            conversation_id="conv-1",
            tenant="tenant-a",
            uploaded_by_user_id="user-1",
        )

    assert len(update_calls) == 1
    assert update_calls[0]["processing_status"] == "unavailable"
    assert update_calls[0]["processing_error_code"] == "processing_failed"
    assert "original remains available" in update_calls[0]["processing_error"]


@pytest.mark.asyncio
async def test_ingest_file_cancellation_rolls_back_before_metadata_is_durable(monkeypatch, tmp_path):
    source_path = tmp_path / "cancelled-before-save.txt"
    source_path.write_text("original")
    deleted_keys = []

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/cancelled-before-save.txt"

        async def delete_file(self, key: str):
            deleted_keys.append(key)

    class _FakeDb:
        async def create_attachment(self, _attachment_data):
            raise asyncio.CancelledError

        async def get_attachment(self, _file_id):
            return None

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    with pytest.raises(asyncio.CancelledError):
        await ingestion_module.ingest_file(
            file_path=str(source_path),
            original_filename="cancelled-before-save.txt",
            agent_id="universal",
            conversation_id="conv-1",
            tenant="tenant-a",
            uploaded_by_user_id="user-1",
        )

    assert deleted_keys == ["attachments/cancelled-before-save.txt"]


@pytest.mark.asyncio
async def test_cancelled_metadata_write_preserves_s3_when_row_is_durable(monkeypatch):
    deleted_keys = []

    async def _save_metadata(_metadata, *, tenant):  # noqa: ARG001
        raise asyncio.CancelledError

    async def _get_metadata(_file_id, *, tenant):  # noqa: ARG001
        return {"file_id": "file-1"}

    class _FakeS3:
        async def delete_file(self, key: str):
            deleted_keys.append(key)

    monkeypatch.setattr(ingestion_module, "save_attachment_metadata", _save_metadata)
    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _get_metadata)

    with pytest.raises(asyncio.CancelledError):
        await ingestion_module._save_metadata_or_rollback_s3(
            {"file_id": "file-1"},
            s3_service=_FakeS3(),
            s3_key="attachments/file-1.txt",
            tenant="tenant-a",
        )

    assert deleted_keys == []


def test_conservative_attachment_token_estimate_bounds_utf8_text():
    text = "🙂" * 100

    assert ingestion_module._conservative_attachment_token_estimate(text) == len(text.encode("utf-8"))


@pytest.mark.asyncio
async def test_ingest_file_marks_attachment_unavailable_when_final_metadata_update_fails(monkeypatch, tmp_path):
    source_path = tmp_path / "metadata-outage.txt"
    source_path.write_text("original")
    stored_rows = []
    update_calls = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "parsed content", "summary": "Parsed"}

        async def parse_full(self, _file_path: str):
            return await self.parse(_file_path)

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/metadata-outage.txt"

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            update_calls.append(metadata)
            if len(update_calls) == 1:
                raise RuntimeError("metadata update unavailable")
            stored_rows[-1].metadata = metadata
            return True

    async def _get_database():
        return _FakeDb()

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 1

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    with pytest.raises(RuntimeError, match="metadata update unavailable"):
        await ingestion_module.ingest_file(
            file_path=str(source_path),
            original_filename="metadata-outage.txt",
            agent_id="universal",
            conversation_id="conv-1",
            tenant="tenant-a",
            uploaded_by_user_id="user-1",
        )

    assert [metadata["processing_status"] for metadata in update_calls] == ["ready", "unavailable"]
    assert stored_rows[0].metadata["processing_error_code"] == "processing_failed"


@pytest.mark.asyncio
async def test_ingest_file_cancellation_during_final_update_marks_unavailable(monkeypatch, tmp_path):
    source_path = tmp_path / "cancelled-final-update.txt"
    source_path.write_text("original")
    stored_rows = []
    update_calls = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "parsed content", "summary": "Parsed"}

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/cancelled-final-update.txt"

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            update_calls.append(metadata)
            if len(update_calls) == 1:
                raise asyncio.CancelledError
            stored_rows[-1].metadata = metadata
            return True

    async def _get_database():
        return _FakeDb()

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 1

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    with pytest.raises(asyncio.CancelledError):
        await ingestion_module.ingest_file(
            file_path=str(source_path),
            original_filename="cancelled-final-update.txt",
            agent_id="universal",
            conversation_id="conv-1",
            tenant="tenant-a",
            uploaded_by_user_id="user-1",
        )

    assert [metadata["processing_status"] for metadata in update_calls] == ["ready", "unavailable"]
    assert stored_rows[0].metadata["processing_error_code"] == "processing_failed"


@pytest.mark.asyncio
async def test_ingest_file_rolls_back_original_when_metadata_persistence_fails(monkeypatch, tmp_path):
    source_path = tmp_path / "persistence-failure.txt"
    source_path.write_text("original")
    deleted_keys: list[str] = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "parsed", "summary": "Parsed"}

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/persistence-failure.txt"

        async def delete_file(self, key: str):
            deleted_keys.append(key)

    class _FakeDb:
        async def create_attachment(self, _attachment_data):
            raise RuntimeError("database unavailable")

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 1

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await ingestion_module.ingest_file(
            file_path=str(source_path),
            original_filename="persistence-failure.txt",
            agent_id="universal",
            conversation_id="conv-1",
            tenant="tenant-a",
            uploaded_by_user_id="user-1",
        )

    assert deleted_keys == ["attachments/persistence-failure.txt"]


@pytest.mark.asyncio
async def test_ingest_file_preserves_database_error_when_s3_rollback_fails(monkeypatch, tmp_path):
    source_path = tmp_path / "rollback-failure.txt"
    source_path.write_text("original")

    class _FakeParser:
        async def parse_full(self, _file_path: str):
            return {"text": "parsed", "summary": "Parsed"}

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/rollback-failure.txt"

        async def delete_file(self, _key: str):
            raise OSError("object store unavailable")

    class _FakeDb:
        async def create_attachment(self, _attachment_data):
            raise RuntimeError("database unavailable")

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 1

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await ingestion_module.ingest_file(
            file_path=str(source_path),
            original_filename="rollback-failure.txt",
            agent_id="universal",
            conversation_id=None,
            tenant="tenant-a",
            uploaded_by_user_id="user-1",
        )


@pytest.mark.asyncio
async def test_ingest_bytes_rejects_zero_size_override(monkeypatch):
    with pytest.raises(ValueError, match="max_size_bytes must be positive"):
        await ingestion_module.ingest_bytes(
            content_bytes=b"content",
            filename="result.txt",
            content_type="text/plain",
            agent_id="universal",
            conversation_id=None,
            tenant="tenant-a",
            source="test",
            max_size_bytes=0,
        )


@pytest.mark.asyncio
async def test_count_attachment_tokens_preserves_litellm_exception(monkeypatch):
    class ProviderTokenError(Exception):
        pass

    original = ProviderTokenError("provider unavailable")

    def raise_provider_error(**_kwargs):
        raise original

    class _FakeLiteLLM:
        token_counter = staticmethod(raise_provider_error)

    monkeypatch.setattr(ingestion_module, "litellm", _FakeLiteLLM)
    monkeypatch.setattr(ingestion_module, "is_litellm_exception", lambda exc: exc is original)

    with pytest.raises(ProviderTokenError) as excinfo:
        await ingestion_module.count_attachment_tokens("hello", model="openai/gpt-5.4")

    assert excinfo.value is original


@pytest.mark.asyncio
async def test_ingest_file_requires_tenant():
    with pytest.raises(ValueError, match="tenant is required for attachment ingestion"):
        await ingestion_module.ingest_file(
            file_path="/tmp/does-not-matter.txt",
            original_filename="a.txt",
            agent_id="agent-a",
            conversation_id="conv-a",
            tenant="",
        )


@pytest.mark.asyncio
async def test_get_attachment_content_requires_tenant_context(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: None)

    with pytest.raises(ValueError, match="tenant is required to fetch attachment"):
        await ingestion_module.get_attachment_content("file-1")


@pytest.mark.asyncio
async def test_get_attachment_metadata_restores_outer_tenant_context(monkeypatch):
    observed_tenants: list[str | None] = []

    class _FakeDb:
        async def get_attachment(self, _file_id: str):
            observed_tenants.append(get_current_tenant())
            return None

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    set_current_tenant("outer-tenant")
    try:
        result = await ingestion_module.get_attachment_metadata("file-1", tenant="inner-tenant")
        assert result is None
        assert observed_tenants == ["inner-tenant"]
        assert get_current_tenant() == "outer-tenant"
    finally:
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_get_attachment_metadata_rejects_padded_file_id_before_database(monkeypatch):
    async def _fake_get_database():
        raise AssertionError("database lookup should not run for padded file_id")

    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.get_attachment_metadata(" file-1 ", tenant="tenant-a")


@pytest.mark.asyncio
async def test_get_attachment_metadata_includes_content_type(monkeypatch):
    class _Attachment:
        id = "file-1"
        filename = "briefing.mp3"
        file_type = ".mp3"
        file_size = 4096
        content_type = "audio/mpeg"
        conversation_id = "conv-1"
        metadata = {
            "text_excerpt": "Quarterly security review findings.",
            "text_excerpt_truncated": False,
        }
        uploaded_at = datetime(2026, 10, 18, 0, 23)
        file_path = "attachments/file-1_briefing.mp3"

    class _FakeDb:
        async def get_attachment(self, _file_id: str):
            return _Attachment()

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    result = await ingestion_module.get_attachment_metadata("file-1", tenant="tenant-a")

    assert result is not None
    assert result["file_type"] == ".mp3"
    assert result["content_type"] == "audio/mpeg"
    assert result["uploaded_at"] == "2026-10-18T00:23:00+00:00"
    assert result["text_excerpt"] == "Quarterly security review findings."
    assert result["text_excerpt_truncated"] is False


@pytest.mark.asyncio
async def test_get_attachment_content_rejects_padded_file_id_before_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file_id")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.get_attachment_content(" file-1 ")


@pytest.mark.asyncio
async def test_get_attachment_content_requires_s3_key(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "original_name": "a.txt", "file_type": ".txt"}

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="has no S3 key"):
        await ingestion_module.get_attachment_content("file-1")


@pytest.mark.asyncio
async def test_get_attachment_content_rejects_mismatched_prefetched_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    def _get_s3_service(_tenant: str):
        raise AssertionError("S3 should not be touched for mismatched metadata")

    monkeypatch.setattr(ingestion_module, "get_s3_service", _get_s3_service)

    with pytest.raises(ValueError, match="Provided metadata does not match attachment file-1"):
        await ingestion_module.get_attachment_content(
            "file-1",
            metadata={"file_id": "file-2", "s3_key": "attachments/file-2.png"},
        )


@pytest.mark.asyncio
async def test_get_attachment_content_raises_on_s3_read_failure(monkeypatch):
    file_id = "file-password-secret"
    tenant = "tenant-password-secret"
    s3_key = "attachments/password-secret"
    log_error = Mock()
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: tenant)

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "s3_key": s3_key}

    class _FakeS3Service:
        async def download_file(self, _s3_key: str):
            raise RuntimeError("api_key=provider-secret")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr(ingestion_module.logger, "error", log_error)

    with pytest.raises(RuntimeError, match=f"Failed to read attachment content for {file_id}"):
        await ingestion_module.get_attachment_content(file_id)

    log_error.assert_called_once_with(
        "Attachment content retrieval from S3 failed",
        event="attachment.content.read_failed",
        data={"include_vision_image": False},
        exc_info=True,
    )
    logged = repr(log_error.call_args)
    assert file_id not in logged
    assert tenant not in logged
    assert s3_key not in logged
    assert "provider-secret" not in logged


@pytest.mark.asyncio
async def test_get_attachment_content_success_even_if_cleanup_fails(monkeypatch):
    file_id = "file-password-secret"
    temp_file_path = "/tmp/password-secret.txt"
    log_info = Mock()
    log_warning = Mock()
    parser_calls: list[str] = []
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-password-secret")

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "s3_key": "attachments/key", "original_name": "a.txt"}

    class _FakeS3Service:
        async def download_file(self, _s3_key: str):
            return temp_file_path

    class _FakeParser:
        async def parse(self, _file_path: str):
            parser_calls.append("preview")
            return {"text": "hello", "summary": "ok"}

        async def parse_full(self, _file_path: str):
            parser_calls.append("full")
            return {"text": "full", "summary": "ok"}

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr(ingestion_module, "get_parser", lambda _file_path: _FakeParser())
    monkeypatch.setattr(ingestion_module.os, "remove", lambda _path: (_ for _ in ()).throw(OSError("nope")))
    monkeypatch.setattr(ingestion_module.logger, "info", log_info)
    monkeypatch.setattr(ingestion_module.logger, "warning", log_warning)

    payload = await ingestion_module.get_attachment_content(file_id)
    assert payload is not None
    assert payload["content"]["text"] == "hello"
    assert parser_calls == ["preview"]
    log_warning.assert_called_once_with(
        "Failed to clean up temporary attachment file",
        event="attachment.content.cleanup_failed",
        exc_info=True,
    )
    log_info.assert_called_once_with(
        "Attachment content retrieved from S3",
        event="attachment.content.retrieved",
        data={"include_vision_image": False, "vision_image_included": False},
    )
    logged = f"{log_warning.call_args!r} {log_info.call_args!r}"
    assert file_id not in logged
    assert temp_file_path not in logged
    assert "password-secret" not in logged

    log_info.reset_mock()
    log_warning.reset_mock()
    full_payload = await ingestion_module.get_attachment_content(file_id, full=True)
    assert full_payload is not None
    assert parser_calls == ["preview", "full"]


@pytest.mark.asyncio
async def test_get_attachment_content_can_include_transient_vision_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")
    downloaded_path = tmp_path / "file-1.png"
    downloaded_path.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
    )

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {
            "file_id": file_id,
            "file_type": ".png",
            "file_path": "/tmp/deleted-upload.png",
            "s3_key": "attachments/file-1.png",
        }

    class _FakeS3Service:
        async def download_file(self, _s3_key: str):
            return str(downloaded_path)

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "[Image: file-1.png]"}

        async def parse_full(self, _file_path: str):
            return await self.parse(_file_path)

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr(ingestion_module, "get_parser", lambda _file_path: _FakeParser())

    payload = await ingestion_module.get_attachment_content("file-1", include_vision_image=True)

    assert payload is not None
    assert payload["metadata"]["file_path"] == "/tmp/deleted-upload.png"
    assert payload["vision_image"]["url"].startswith("data:image/png;base64,")
    assert payload["vision_image"]["mime_type"] == "image/png"
    assert payload["vision_image"]["detail"] in {"low", "high"}
    assert not downloaded_path.exists()


@pytest.mark.asyncio
async def test_fetch_attachment_bytes_rejects_padded_file_id_before_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file_id")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.fetch_attachment_bytes(" file-1 ")


@pytest.mark.asyncio
async def test_delete_attachment_requires_tenant_context(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: None)

    with pytest.raises(ValueError, match="tenant is required to delete attachment"):
        await ingestion_module.delete_attachment("file-1")


@pytest.mark.asyncio
async def test_delete_attachment_rejects_padded_file_id_before_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file_id")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.delete_attachment(" file-1 ")


@pytest.mark.asyncio
async def test_delete_attachment_raises_on_s3_delete_failure(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "s3_key": "attachments/key", "file_path": None}

    class _FakeS3Service:
        async def delete_file(self, _s3_key: str):
            raise RuntimeError("s3 delete failed")

    class _FakeDb:
        async def delete_attachment(self, _file_id: str):
            return True

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    with pytest.raises(RuntimeError, match="Failed to delete S3 object for attachment file-1"):
        await ingestion_module.delete_attachment("file-1")


@pytest.mark.asyncio
async def test_pptx_read_requires_checksum_before_accessing_storage(monkeypatch):
    storage = Mock()
    monkeypatch.setattr(ingestion_module, "get_s3_service", storage)

    with pytest.raises(ValueError, match="missing its original checksum; re-upload"):
        await ingestion_module.get_attachment_content(
            "file-1",
            tenant="tenant-a",
            metadata={"file_id": "file-1", "file_type": ".pptx", "s3_key": "attachments/deck.pptx"},
        )

    storage.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("content_hash", [None, "", "invalid-sha256"])
async def test_pptx_delete_validates_checksum_before_deleting_any_data(monkeypatch, tmp_path, content_hash):
    original = tmp_path / "deck.pptx"
    original.write_bytes(b"retained original")
    storage = Mock()
    db = SimpleNamespace(delete_attachment=AsyncMock())
    monkeypatch.setattr(ingestion_module, "get_s3_service", storage)

    with pytest.raises(ValueError, match="checksum"):
        await ingestion_module._delete_attachment_data(
            "file-1",
            {"s3_key": "attachments/deck.pptx", "file_path": str(original), "content_hash": content_hash},
            db=db,
            tenant="tenant-a",
        )

    assert original.read_bytes() == b"retained original"
    storage.assert_not_called()
    db.delete_attachment.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_old_attachments_requires_positive_days():
    with pytest.raises(ValueError, match="days must be a positive integer"):
        await ingestion_module.cleanup_old_attachments(days=0, tenant="tenant-a")


@pytest.mark.asyncio
async def test_find_existing_attachment_filters_before_limiting(monkeypatch):
    queries: list[dict] = []
    matching_row = SimpleNamespace(
        id="550e8400-e29b-41d4-a716-446655440000",
        filename="report.csv",
        file_size=128,
        content_type="text/csv",
    )

    class _FakeDb:
        async def search_attachments(self, **kwargs):
            queries.append(kwargs)
            return [matching_row]

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.find_existing_attachment_by_hash(
        conversation_id="conv-1",
        source="report_csv",
        content_hash="hash-1",
        filename="report.csv",
        content_type="text/csv",
        tenant="tenant-a",
    )

    assert result == {
        "file_id": matching_row.id,
        "name": matching_row.filename,
        "size": matching_row.file_size,
        "content_type": matching_row.content_type,
    }
    assert queries == [
        {
            "conversation_id": "conv-1",
            "source": "report_csv",
            "content_hash": "hash-1",
            "filename": "report.csv",
            "content_type": "text/csv",
            "limit": 1,
        }
    ]


@pytest.mark.asyncio
async def test_cleanup_old_attachments_deletes_all_matches_in_batches(monkeypatch):
    cutoff_now = datetime(2026, 8, 29, 12, 0, 0)
    rows = [
        SimpleNamespace(id=f"file-{index}", file_path=None, metadata={"s3_key": f"key-{index}"}) for index in range(205)
    ]
    search_calls: list[dict] = []
    deleted_ids: list[str] = []

    class _FakeDb:
        async def search_attachments(self, **kwargs):
            search_calls.append(kwargs)
            return rows[: kwargs["limit"]]

        async def delete_attachment(self, file_id: str):
            deleted_ids.append(file_id)
            rows[:] = [row for row in rows if row.id != file_id]
            return True

    class _FakeS3:
        async def delete_file(self, key: str):
            assert key.startswith("key-")

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "utc_now_naive", lambda: cutoff_now)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    deleted_count = await ingestion_module.cleanup_old_attachments(days=30, tenant="tenant-a")

    assert deleted_count == 205
    assert deleted_ids == [f"file-{index}" for index in range(205)]
    assert [call["limit"] for call in search_calls] == [100, 100, 100, 100]
    assert all(call["uploaded_before"] == cutoff_now - timedelta(days=30) for call in search_calls)


@pytest.mark.asyncio
async def test_ingest_file_estimates_instead_of_tokenizing_an_unbounded_preview(monkeypatch, tmp_path):
    """Defence in depth behind the parsers' own preview bounds.

    Token counting is CPU-bound and linear in input length, and it runs inside
    the upload request. Every preview parser bounds its text far below this
    guard, so text past it means a parser lost its bound — estimate rather than
    spend minutes in the tokenizer. This caps CPU only: the parser has already
    allocated the string by the time it arrives here.
    """
    source_path = tmp_path / "unbounded.csv"
    source_path.write_text("original")
    oversized_text = "E" * (ingestion_module.MAX_TOKENIZER_INPUT_CHARS + 1)
    stored_rows = []
    tokenizer_calls = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": oversized_text, "summary": "Unbounded preview"}

        async def parse_full(self, _file_path: str):
            return await self.parse(_file_path)

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/unbounded.csv"

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            stored_rows[-1].metadata = metadata
            return True

    async def _count_tokens(text: str, model: str | None = None):  # noqa: ARG001
        tokenizer_calls.append(len(text))
        return 1

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename="unbounded.csv",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert tokenizer_calls == []
    assert result["metadata"]["estimated_tokens"] == len(oversized_text.encode("utf-8"))
    assert result["metadata"]["content_preview_truncated"] is True
    assert result["metadata"]["processing_status"] == "ready"


@pytest.mark.asyncio
async def test_ingest_file_still_tokenizes_a_preview_within_the_guard(monkeypatch, tmp_path):
    """The guard is a backstop for a lost bound, not a new cap on real previews."""
    source_path = tmp_path / "bounded.csv"
    source_path.write_text("original")
    parsed_text = "E" * ingestion_module.MAX_TOKENIZER_INPUT_CHARS
    stored_rows = []
    tokenizer_calls = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": parsed_text, "summary": "Bounded preview"}

        async def parse_full(self, _file_path: str):
            return await self.parse(_file_path)

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/bounded.csv"

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

        async def update_attachment_metadata(self, _file_id, metadata):
            stored_rows[-1].metadata = metadata
            return True

    async def _count_tokens(text: str, model: str | None = None):  # noqa: ARG001
        tokenizer_calls.append(len(text))
        return 42

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename="bounded.csv",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert tokenizer_calls == [len(parsed_text)]
    assert result["metadata"]["estimated_tokens"] == 42


@pytest.mark.asyncio
async def test_content_read_reports_parse_failure_without_returning_error_prose_or_mutating_metadata(
    monkeypatch, tmp_path
):
    path = tmp_path / "scenarios.csv"
    path.write_text("Case,Value\nBase,10\nNotes,with,commas\n", encoding="utf-8")
    metadata = {
        "file_id": "2f8802d5-20a4-462e-b65f-63c906b04a3c",
        "file_type": ".csv",
        "s3_key": "original",
        "processing_status": "ready",
    }
    download = AsyncMock(return_value=str(path))
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: SimpleNamespace(download_file=download))

    payload = await ingestion_module.get_attachment_content(
        "2f8802d5-20a4-462e-b65f-63c906b04a3c", tenant="test-tenant", metadata=metadata
    )

    assert payload["metadata"]["processing_status"] == "unavailable"
    assert payload["metadata"]["processing_error_code"] == "parse_failed"
    assert payload["content"]["text"] == ""
    assert payload["content"]["summary"] == payload["metadata"]["processing_error"]
    assert metadata["processing_status"] == "ready"
    download.assert_awaited_once_with("original")
