"""Goals & background jobs (Bugspray area ``background``) against the live stack.

Batches and goal turns run only in the WORKER_MODE=worker process; the API
process enqueues them. Goal turns are scripted through the objective text, which
the goal's agent turns see as their user message.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import uuid

import httpx
import pytest

from tests.stack_e2e.control_helpers import OPENAI_MODEL, new_user, poll, script, served_step
from tests.stack_e2e.stack_client import MAIN_AGENT_ID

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


# --------------------------------------------------------------------------- goals
def _conversation(api: httpx.Client, user: dict) -> str:
    response = api.post("/conversations", json={"agent_id": MAIN_AGENT_ID, "origin_type": "user_chat"}, headers=user)
    assert response.status_code == 200, response.text
    return response.json()["conversation"]["id"]


def _goal(api: httpx.Client, conversation_id: str, user: dict) -> dict:
    response = api.get(f"/conversations/{conversation_id}/goal", headers=user)
    assert response.status_code == 200, response.text
    return response.json()


def _goal_events(api: httpx.Client, conversation_id: str, user: dict) -> list[dict]:
    response = api.get(f"/conversations/{conversation_id}/goal/events", headers=user)
    assert response.status_code == 200, response.text
    return response.json()["events"]


def _idle(api: httpx.Client, conversation_id: str, user: dict) -> None:
    poll(
        lambda: api.get(f"/conversations/{conversation_id}/runs", headers=user).json()["runs"],
        lambda runs: runs and all(run["status"] not in {"queued", "running"} for run in runs),
        what="goal runs finished",
    )


def _settled(api: httpx.Client, conversation_id: str, user: dict, *, after_sequence: int = 0) -> list[dict]:
    """Wait until the goal's latest worker continuation (newer than ``after_sequence``) has checkpointed.

    A goal turn records ``continuation_started`` and, after its run has already ended, checkpoints the goal
    (a version bump). A user action that reads the goal before that checkpoint targets a stale version.
    """

    def done(events: list[dict]) -> bool:  # newest first
        started = [e["sequence"] for e in events if e["event_type"] == "continuation_started"]
        if not started or max(started) <= after_sequence:
            return False
        return any(
            e["event_type"] == "checkpointed" and e["actor_type"] == "system" and e["sequence"] > max(started)
            for e in events
        )

    return poll(lambda: _goal_events(api, conversation_id, user), done, what="goal continuation checkpointed")


def _action(api: httpx.Client, conversation_id: str, user: dict, action: str) -> dict:
    response = api.post(f"/conversations/{conversation_id}/goal/{action}", headers=user)
    assert response.status_code in {200, 202}, f"{action}: {response.text}"
    return response.json()


# --------------------------------------------------------------------------- WF:background/conversation-goal
def test_goal_lifecycle_pause_resume_check_now_cancel_reopen_archive(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if a goal isn't created open with its criteria, its worker turn never runs, a lifecycle action
    doesn't move it to the right status, or the conversation summary doesn't track the open goal."""
    user, other = new_user(), new_user()
    marker = script(provider, turns=[[{"text": "Started on it."}], [{"text": "Checked again."}]])
    conversation_id = _conversation(api, user)
    try:
        created = api.post(
            f"/conversations/{conversation_id}/goal",
            json={"objective": f"Collect three quotes {marker}", "criteria": [{"title": "Three quotes collected"}]},
            headers=user,
        )
        assert created.status_code == 201, created.text
        goal = created.json()["goal"]
        assert goal["status"] == "in_progress" and goal["is_active"] is True
        assert [c["title"] for c in created.json()["criteria"]] == ["Three quotes collected"]
        assert api.get(f"/conversations/{conversation_id}/goal", headers=other).status_code in {403, 404}

        # The worker runs the goal's first agent turn.
        poll(lambda: served_step(provider, marker, 0), bool, what="goal start turn reached the model")
        _idle(api, conversation_id, user)
        # The start job checkpoints the goal (a version bump) after its run ends; actions taken before that
        # target a stale version, and the worker drops a check-now whose version moved on.
        events = poll(
            lambda: _goal_events(api, conversation_id, user),
            lambda events: any(event["event_type"] == "checkpointed" for event in events),
            what="goal start turn checkpointed",
        )
        assert events[-1]["event_type"] == "created", events  # newest first
        overview = _goal(api, conversation_id, user)
        assert overview["goal"]["id"] == goal["id"] and overview["goal"]["status"] in {"in_progress", "waiting"}
        summary = api.get(f"/conversations/{conversation_id}", headers=user).json()
        assert summary["has_active_goal"] is True and summary["active_goal_id"] == goal["id"]

        edited = api.patch(
            f"/conversations/{conversation_id}/goal",
            json={
                "expected_version": overview["goal"]["version"],
                "summary": "Narrowed the objective.",
                "objective": f"Collect two quotes {marker}",
            },
            headers=user,
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["goal"]["objective"] == f"Collect two quotes {marker}"

        assert _action(api, conversation_id, user, "pause")["goal"]["status"] == "paused"
        paused_check = api.post(f"/conversations/{conversation_id}/goal/check-now", headers=user)
        assert paused_check.status_code == 409 and paused_check.json()["detail"] == "Resume the goal first."
        resumed = _action(api, conversation_id, user, "resume")["goal"]
        assert resumed["status"] in {"in_progress", "waiting"} and resumed["is_paused"] is False

        before_check = max(e["sequence"] for e in _goal_events(api, conversation_id, user))
        _action(api, conversation_id, user, "check-now")
        poll(lambda: served_step(provider, marker, 0, turn=1), bool, what="check-now turn reached the model")
        _idle(api, conversation_id, user)
        # Cancel reads the goal's current version; wait for the check-now turn's checkpoint to land first.
        _settled(api, conversation_id, user, after_sequence=before_check)
        assert (
            len({run["id"] for run in api.get(f"/conversations/{conversation_id}/runs", headers=user).json()["runs"]})
            >= 2
        )

        assert _action(api, conversation_id, user, "cancel")["goal"]["status"] == "cancelled"
        assert api.get(f"/conversations/{conversation_id}", headers=user).json()["has_active_goal"] is False
        reopened = _action(api, conversation_id, user, "reopen")["goal"]
        assert reopened["id"] == goal["id"] and reopened["status"] in {"in_progress", "waiting"}
        assert api.get(f"/conversations/{conversation_id}", headers=user).json()["has_active_goal"] is True
        _idle(api, conversation_id, user)

        history = list(reversed(_goal_events(api, conversation_id, user)))
        assert history[0]["event_type"] == "created", history
        reached = [event["to_status"] for event in history if event["to_status"]]
        for status in ("paused", "cancelled"):
            assert status in reached, reached
        assert reached.index("cancelled") > reached.index("paused")
        assert reached[-1] in {"in_progress", "waiting"}, reached  # reopened

        archived = _action(api, conversation_id, user, "archive")["goal"]
        assert archived["is_archived"] is True
        assert api.get(f"/conversations/{conversation_id}", headers=user).json()["has_active_goal"] is False
        # An archived goal is no longer the conversation's visible goal.
        assert api.get(f"/conversations/{conversation_id}/goal/events", headers=user).status_code == 404
    finally:
        api.delete(f"/conversations/{conversation_id}", headers=user)


# --------------------------------------------------------------------------- WF:background/goal-wait-resume
def test_goal_waits_for_an_artifact_review_and_the_worker_resumes_it(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if a goal waiting on a review artifact isn't acknowledged as waiting, another user can resolve it,
    or the owner's artifact action doesn't make the worker resume and complete the goal."""
    user, other = new_user(), new_user()
    draft = {"to": "pat@example.com", "subject": f"Quote {uuid.uuid4().hex[:6]}", "body": "Hi Pat"}
    wait_turn = [
        # create_artifact_for_review is retired: create_artifact opens the review request for a review type, and
        # wait_for_artifact_response resolves the conversation's latest artifact of that type.
        {"tool": "create_artifact", "arguments": {"artifact_type": "draft_email", "content": draft}},
        {
            "tool": "wait_for_artifact_response",
            "arguments": {"summary": "Waiting for you to send the email.", "artifact_type": "draft_email"},
        },
        {"text": "Please review and send the draft."},
    ]
    marker = script(provider, turns=[wait_turn])
    conversation_id = _conversation(api, user)
    try:
        created = api.post(
            f"/conversations/{conversation_id}/goal",
            json={"objective": f"Email Pat {marker}", "criteria": [{"title": "Pat has the email"}]},
            headers=user,
        )
        assert created.status_code == 201, created.text
        [criterion] = created.json()["criteria"]
        # The resume turn completes the goal with evidence for its (server-assigned) criterion.
        evidence = [{"source_type": "user_confirmation", "source_id": "draft_email", "summary": "User sent it."}]
        complete = {
            "summary": "The email was sent.",
            "evidence": evidence,
            "criterion_updates": [{"criterion_id": criterion["id"], "status": "satisfied", "evidence": evidence}],
        }
        script(
            provider,
            marker=marker,
            turns=[wait_turn, [{"tool": "complete_goal", "arguments": complete}, {"text": "Done."}]],
        )

        waiting = poll(
            lambda: _goal(api, conversation_id, user),
            lambda overview: overview["goal"]["status"] == "waiting",
            what="goal waiting on the review",
        )
        assert waiting["goal"]["current_status_message"] == "Waiting for you to send the email."
        assert waiting["attention"]["kind"] == "needs_review"
        [artifact] = api.get(f"/conversations/{conversation_id}/artifacts", headers=user).json()
        assert artifact["artifact_type"] == "draft_email" and artifact["content"]["subject"] == draft["subject"]
        acknowledgement = next(e for e in _goal_events(api, conversation_id, user) if e["to_status"] == "waiting")
        assert acknowledgement["outcome"] == "ask_user"
        assert acknowledgement["source_event_id"] == f"artifact:{artifact['id']}"
        _idle(api, conversation_id, user)

        # Another user can't resolve the review.
        intruder = api.patch(f"/artifacts/{artifact['id']}/state", json={"state": {"sent": True}}, headers=other)
        assert intruder.status_code in {403, 404}, intruder.text
        assert _goal(api, conversation_id, user)["goal"]["status"] == "waiting"
        assert not served_step(provider, marker, 0, turn=1)

        sent = api.patch(
            f"/artifacts/{artifact['id']}/state",
            json={"state": {"sent": True, "sent_at": "2026-11-11T10:00:00Z"}},
            headers=user,
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["state"]["sent"] is True and sent.json()["resolved_review_marker_id"]

        completed = poll(
            lambda: _goal(api, conversation_id, user),
            lambda overview: overview["goal"]["status"] == "completed",
            what="worker resumed and completed the goal",
            timeout=90,
        )
        assert served_step(provider, marker, 0, turn=1)
        assert completed["goal"]["completed_at"]
        assert [c["status"] for c in completed["criteria"]] == ["satisfied"]
        runs = api.get(f"/conversations/{conversation_id}/runs", headers=user).json()["runs"]
        assert {run["metadata"]["origin_type"] for run in runs} >= {"goal_started", "goal_progress"}, runs
        final = next(e for e in _goal_events(api, conversation_id, user) if e["to_status"] == "completed")
        assert final["outcome"] == "complete" and final["summary"] == "The email was sent."
    finally:
        api.delete(f"/conversations/{conversation_id}", headers=user)
