from pathlib import Path

from framework.batch.models import JobResultsResponse, JobStatusResponse, OperationJobResponse
from framework.utils.file_parsers import parse_upload_file

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "batch_upload_files"


def _fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text()


def test_parse_upload_file_accepts_repository_sample_formats():
    """Batch uploads accept the repository's JSONL, JSON, and CSV sample files."""
    jsonl_items = parse_upload_file(_fixture("emails.jsonl"))
    json_items = parse_upload_file(_fixture("emails.json"))
    csv_items = parse_upload_file(_fixture("emails.csv"))

    assert len(jsonl_items) == 5
    assert len(json_items) == 3
    assert len(csv_items) == 3
    assert jsonl_items[0]["metadata"]["subject"] == "Password Reset Help"
    assert json_items[1]["metadata"]["from"] == "ceo@acme.com"
    assert csv_items[2]["subject"] == "Bug Report: Export Crash"


def test_batch_response_models_serialize_current_public_fields():
    """Batch response models expose the current API field names."""
    job_response = OperationJobResponse(id="job_123", status="queued", total_items=100)
    status_response = JobStatusResponse(
        id="job_123",
        status="processing",
        progress={"processed": 50, "total": 100, "percent": 50.0},
        created_by_user_id="usr_123",
        created_at="2026-04-27T00:00:00Z",
        started_at="2026-04-27T00:00:01Z",
        completed_at=None,
        error=None,
        metadata={"operation": "label"},
    )
    results_response = JobResultsResponse(
        id="job_123",
        status="completed",
        offset=0,
        limit=1000,
        results=[
            {"index": 0, "success": True, "result": {"category": "Support"}, "error": None},
            {"index": 1, "success": True, "result": {"category": "Sales"}, "error": None},
        ],
    )

    assert job_response.model_dump() == {"id": "job_123", "status": "queued", "total_items": 100}
    assert status_response.progress["percent"] == 50.0
    assert results_response.results[1]["result"] == {"category": "Sales"}
