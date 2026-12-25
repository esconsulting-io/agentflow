"""Characterization of the per-page and per-item steps of a KB ingest job."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest

from agentflow_core.batch import kb_ingest_steps
from agentflow_core.batch.job_store import PendingJobItem
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.knowledge.source_files import SourceProcessingFailure

_OWNERSHIP: Any = SimpleNamespace(job_id="job-1")


async def test_begin_kb_source_records_claims_nothing_for_a_legacy_s3_key_page(monkeypatch) -> None:
    begin = AsyncMock()
    monkeypatch.setattr(kb_ingest_steps, "begin_source_processing", begin)
    kb: Any = SimpleNamespace(id=str(uuid.uuid4()))

    records = await kb_ingest_steps._begin_kb_source_records(
        kb, [PendingJobItem(index=0, data={"s3_key": "a.pdf"})], _OWNERSHIP
    )

    assert records == {}
    begin.assert_not_awaited()


async def test_ingest_kb_source_records_a_legacy_item_success() -> None:
    kb: Any = SimpleNamespace(add_content=AsyncMock(return_value={"chunks": 3}))

    record, failure = await kb_ingest_steps._ingest_kb_source(kb, 4, "a.pdf", source_records={}, ownership=_OWNERSHIP)

    assert record == {"index": 4, "success": True, "result": {"chunks": 3}, "error": None}
    assert failure is None
    kb.add_content.assert_awaited_once_with(s3_key="a.pdf", force_reprocess=True)


async def test_ingest_kb_source_processes_a_versioned_source_under_the_lease(monkeypatch) -> None:
    async def run_under_lease(awaitable: Any, ownership: Any) -> Any:
        assert ownership is _OWNERSHIP
        return await awaitable

    monkeypatch.setattr(kb_ingest_steps, "run_with_processing_lease", run_under_lease)
    source = SimpleNamespace(document_id="doc-1", generation=uuid.uuid4())
    kb: Any = SimpleNamespace(process_file_incrementally=AsyncMock(return_value="ok"))

    record, failure = await kb_ingest_steps._ingest_kb_source(
        kb, 0, "a.pdf", source_records={0: source}, ownership=_OWNERSHIP
    )

    assert record == {"index": 0, "success": True, "result": "ok", "error": None}
    assert failure is None
    kb.process_file_incrementally.assert_awaited_once_with(
        s3_key="a.pdf", force_reprocess=True, source_record=source, job_ownership=_OWNERSHIP
    )


async def test_ingest_kb_source_fails_a_missing_key_and_reports_the_versioned_source() -> None:
    source = SimpleNamespace(document_id="doc-1", generation=uuid.uuid4())

    record, failure = await kb_ingest_steps._ingest_kb_source(
        SimpleNamespace(), 2, "  ", source_records={2: source}, ownership=_OWNERSHIP
    )

    assert record == {
        "index": 2,
        "success": False,
        "result": None,
        "error": "File processing failed: Missing s3_key for KB ingest item",
    }
    assert failure == SourceProcessingFailure(
        document_id="doc-1",
        generation=source.generation,
        error_message="File processing failed: Missing s3_key for KB ingest item",
    )


async def test_ingest_kb_source_fails_a_legacy_item_without_a_source_failure() -> None:
    kb: Any = SimpleNamespace(add_content=AsyncMock(side_effect=RuntimeError("boom")))

    record, failure = await kb_ingest_steps._ingest_kb_source(kb, 1, "a.pdf", source_records={}, ownership=_OWNERSHIP)

    assert record["success"] is False
    assert record["error"].startswith("File processing failed: ")
    assert failure is None


async def test_ingest_kb_source_propagates_a_lost_claim() -> None:
    kb: Any = SimpleNamespace(add_content=AsyncMock(side_effect=BatchJobClaimLost("lost")))

    with pytest.raises(BatchJobClaimLost):
        await kb_ingest_steps._ingest_kb_source(kb, 1, "a.pdf", source_records={}, ownership=_OWNERSHIP)
