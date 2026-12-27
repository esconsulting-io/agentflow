"""Background jobs (Bugspray area ``background``) against the live stack."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import uuid

import httpx
import pytest

from tests.stack_e2e.control_helpers import OPENAI_MODEL, new_user, poll

pytestmark = [pytest.mark.stack, pytest.mark.live]

EMAILS_CSV = Path(__file__).resolve().parents[1] / "fixtures" / "batch_upload_files" / "emails.csv"
TERMINAL_BATCH = {"completed", "failed", "cancelled"}
# Known bug on main (see test_stack.py): inline completion items fail provider admission in the
# worker because the batch path binds no funding context. Items must end in exactly one of these.
FUNDING_BUG = "Redis admission requires a trusted funding context"


def _batch(api: httpx.Client, batch_id: str, user: dict | None = None) -> dict:
    response = api.get(f"/batches/{batch_id}", headers=user or {})
    assert response.status_code == 200, response.text
    return response.json()


def _results(api: httpx.Client, batch_id: str) -> list[dict]:
    response = api.get(f"/batches/{batch_id}/output", params={"format": "json"})
    assert response.status_code == 200, response.text
    assert response.json()["has_more"] is False
    return response.json()["results"]


def _assert_item_finished(item: dict) -> None:
    assert item["processed_at"], item
    if item["status"] == "completed":
        assert item["result"], item
    else:
        assert item["status"] == "failed" and item["error"] == FUNDING_BUG, item


# --------------------------------------------------------------------------- WF:background/batch-job
def test_uploaded_batch_streams_to_terminal_and_is_private_to_its_owner(api: httpx.Client) -> None:
    """Fails if an uploaded CSV batch isn't drained by the worker, the stream doesn't reach a terminal status,
    the output formats disagree with the input, or another user can see the batch."""
    owner, other = new_user(), new_user()
    rows = list(csv.DictReader(EMAILS_CSV.open()))
    with EMAILS_CSV.open("rb") as handle:
        response = api.post(
            "/batches/upload",
            files={"file": ("emails.csv", handle, "text/csv")},
            data={"system_prompt": "Classify the email.", "model": OPENAI_MODEL},
            headers=owner,
        )
    assert response.status_code == 200, response.text
    batch_id = response.json()["id"]
    assert response.json()["status"] == "queued" and response.json()["total_items"] == len(rows)
    try:
        statuses = []
        with api.stream("GET", f"/batches/{batch_id}/stream", params={"poll_interval": 0.2}, headers=owner) as stream:
            assert stream.status_code == 200
            assert stream.headers["content-type"].startswith("text/event-stream")
            for line in stream.iter_lines():
                if line.startswith("data: "):
                    event = json.loads(line.removeprefix("data: "))
                    if event.get("type") == "batch.status":
                        statuses.append((event["job"]["status"], event["job"]["progress"]["processed"]))
        assert statuses and statuses[-1] == ("completed", len(rows)), statuses
        assert _batch(api, batch_id, owner)["created_by_user_id"].startswith("afp:v1:human:")

        output = api.get(f"/batches/{batch_id}/output", params={"format": "json"}, headers=owner).json()
        assert output["total"] == len(rows) and output["status"] == "completed"
        assert [item["input"]["content"] for item in output["results"]] == [row["content"] for row in rows]
        assert [item["input"]["subject"] for item in output["results"]] == [row["subject"] for row in rows]
        for item in output["results"]:
            _assert_item_finished(item)
        jsonl = api.get(f"/batches/{batch_id}/output", params={"format": "jsonl"}, headers=owner)
        assert jsonl.headers["content-type"].startswith("application/x-ndjson")
        assert [json.loads(line)["index"] for line in jsonl.text.splitlines()] == list(range(len(rows)))
        as_csv = api.get(f"/batches/{batch_id}/output", params={"format": "csv"}, headers=owner)
        assert as_csv.headers["content-type"].startswith("text/csv")
        assert len(list(csv.DictReader(io.StringIO(as_csv.text)))) == len(rows)

        assert batch_id in [row["id"] for row in api.get("/batches", headers=owner).json()["jobs"]]
        assert batch_id not in [row["id"] for row in api.get("/batches", headers=other).json()["jobs"]]
        for path in (f"/batches/{batch_id}", f"/batches/{batch_id}/output", f"/batches/{batch_id}/stream"):
            assert api.get(path, headers=other).status_code == 404, path
        assert api.post(f"/batches/{batch_id}/cancel", headers=other).status_code == 404
        assert api.delete(f"/batches/{batch_id}", headers=other).status_code == 404
    finally:
        assert api.delete(f"/batches/{batch_id}", headers=owner).status_code == 204


# --------------------------------------------------------------------------- WF:background/batch-cancel-retry
def test_cancel_running_batch_then_retry_only_failed_items_and_delete(api: httpx.Client) -> None:
    """Fails if cancelling a running batch doesn't stop its pending items, retry-failed re-queues anything but
    the failed items, or a running batch can be deleted / a deleted one is still readable."""
    items = [{"content": f"item {index} {uuid.uuid4().hex[:6]}"} for index in range(600)]
    response = api.post(
        "/batches", json={"items": items, "system_prompt": "Repeat.", "model": OPENAI_MODEL, "max_concurrent": 1}
    )
    assert response.status_code == 200, response.text
    batch_id = response.json()["id"]
    retry_id = None
    try:
        poll(
            lambda: _batch(api, batch_id),
            lambda job: job["status"] == "processing" and 0 < job["progress"]["processed"] < len(items),
            what="batch part-way through",
            timeout=60,
        )
        assert api.delete(f"/batches/{batch_id}").status_code == 409
        cancel = api.post(f"/batches/{batch_id}/cancel")
        assert cancel.status_code == 200, cancel.text
        assert cancel.json()["status"] == "cancelled"
        assert _batch(api, batch_id)["status"] == "cancelled"

        results = _results(api, batch_id)
        assert len(results) == len(items)
        by_status: dict[str, list[dict]] = {}
        for item in results:
            by_status.setdefault(item["status"], []).append(item)
        assert set(by_status) <= {"completed", "failed", "cancelled"}, set(by_status)
        assert by_status.get("cancelled"), "cancel left no pending item unprocessed"
        processed = [item for item in results if item["status"] != "cancelled"]
        for item in processed:
            _assert_item_finished(item)
        # No further items are processed after the cancel.
        poll(lambda: _results(api, batch_id), lambda again: again == results, what="results stable", timeout=5)
        assert api.post(f"/batches/{batch_id}/cancel").json()["status"] == "cancelled"

        failed = by_status.get("failed", [])
        if not failed:
            assert api.post(f"/batches/{batch_id}/retry-failed").status_code == 409
            return
        retry = api.post(f"/batches/{batch_id}/retry-failed")
        assert retry.status_code == 200, retry.text
        retry_id = retry.json()["id"]
        assert retry_id != batch_id and retry.json()["total_items"] == len(failed)
        poll(lambda: _batch(api, retry_id), lambda job: job["status"] in TERMINAL_BATCH, what="retry finished")
        retried = _results(api, retry_id)
        assert [item["input"]["content"] for item in retried] == [item["input"]["content"] for item in failed]
        cancelled_inputs = {item["input"]["content"] for item in by_status["cancelled"]}
        assert not cancelled_inputs & {item["input"]["content"] for item in retried}
    finally:
        for job_id in filter(None, (retry_id, batch_id)):
            if _batch(api, job_id)["status"] not in TERMINAL_BATCH:
                api.post(f"/batches/{job_id}/cancel")
            assert api.delete(f"/batches/{job_id}").status_code == 204
            assert api.get(f"/batches/{job_id}").status_code == 404
