"""Cancellation & approvals (Bugspray area ``control``) against the live stack.

The scripted provider (``fake_llm_scripts.py``) makes the model call real tools
(``calculator``, ``ask_question``, a background sub-agent) or stream slowly, so
each test drives the product's own pause/resume and cancellation paths.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from tests.stack_e2e.control_helpers import (
    MAIN_AGENT_TOOL,
    OPENAI_MODEL,
    LiveChat,
    chat_body,
    new_user,
    poll,
    root_end,
    script,
    scripted_subagent,
    served_step,
)
from tests.stack_e2e.platform_helpers import signed_user
from tests.stack_e2e.stack_client import MAIN_AGENT_ID

pytestmark = [pytest.mark.stack, pytest.mark.live]

ADD_2_3 = {"tool": "calculator", "arguments": {"number1": 2, "number2": 3, "operator": "+"}}
SLOW = {"text": "slow " * 60, "chunks": 60, "delay": 0.5}  # ~30 s unless cancelled


def _text_deltas(live: LiveChat) -> list[dict]:
    return [e for e in live.events if e["type"] == "delta" and isinstance(e.get("content"), str)]


def _timeline(api: httpx.Client, conversation_id: str, headers: dict | None = None) -> list[dict]:
    response = api.get(f"/conversations/{conversation_id}/timeline", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["messages"]


def _require_approval(api: httpx.Client, agent_id: str, tool: str, timeout_seconds: int) -> None:
    [tool_id] = [row["id"] for row in api.get(f"/agents/{agent_id}/tools").json() if row["name"] == tool]
    response = api.put(
        f"/agents/{agent_id}/tools/{tool_id}", json={"approval_required": True, "approval_timeout": timeout_seconds}
    )
    assert response.status_code == 200, response.text
    assignment = response.json()["assignment"]
    assert assignment["approval_required"] is True and assignment["approval_timeout"] == timeout_seconds


def _owner() -> dict[str, str]:
    """A regular user who owns the run: a tenant admin's cancel is recorded as an admin action instead."""
    return signed_user(f"stack-e2e-owner-{uuid.uuid4().hex[:12]}")


def _assert_cancelled(live: LiveChat, api: httpx.Client, headers: dict | None = None) -> None:
    events = live.join()
    assert "run_cancelled" in live.types(), live.types()
    assert root_end(events)["result"]["terminal_outcome"] == "user_stopped"
    # The scripted provider was streaming 60 chunks; cancellation stopped it early.
    assert len(_text_deltas(live)) < 60
    timeline = _timeline(api, live.conversation_id, headers)
    assert [m["content"] for m in timeline if m["type"] == "event"] == ["User cancelled conversation run"], timeline


# --------------------------------------------------------------------------- WF:control/cancel-run
def test_cancel_run_by_run_id_stops_stream_and_rejects_other_users(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a running turn isn't listed, can be cancelled by another user, or doesn't stop with an event."""
    owner = _owner()
    body = chat_body(f"go {script(provider, SLOW)}", tools=[MAIN_AGENT_TOOL], model=OPENAI_MODEL)
    live = LiveChat(api, MAIN_AGENT_ID, body, headers=owner)
    run_id = live.run_id
    root_call_id = live.wait_type("start")["call_id"]
    live.wait_for(lambda e: e["type"] == "delta" and e.get("content") == "slow ", what="first slow chunk")

    active = api.get("/cancel/active-calls", headers=owner)
    assert active.status_code == 200, active.text
    assert root_call_id in active.json()["active_calls"]
    intruder = signed_user(f"stack-e2e-intruder-{uuid.uuid4().hex[:12]}")
    assert root_call_id not in api.get("/cancel/active-calls", headers=intruder).json()["active_calls"]
    rejected = api.post(f"/cancel/run/{run_id}", headers=intruder)
    assert rejected.status_code in {403, 404}, rejected.text
    assert not live.finished

    response = api.post(f"/cancel/run/{run_id}", headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "cancelled" and body["fully_cancelled"] is True and body["system_event_written"] is True
    assert body["root_call_id"] == root_call_id
    _assert_cancelled(live, api, owner)
    assert root_call_id not in api.get("/cancel/active-calls", headers=owner).json()["active_calls"]
    api.delete(f"/conversations/{live.conversation_id}", headers=owner)


def test_cancel_by_conversation_message_stops_a_running_sub_agent(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if cancelling by (conversation, message) doesn't stop the blocking sub-agent the turn is waiting on."""
    with scripted_subagent(api, tools=["calculator"]) as sub_agent_id:
        name = api.get(f"/agents/{sub_agent_id}").json()["name"]
        child = script(provider, SLOW)
        parent = script(provider, {"tool": name, "arguments": {"message": f"work {child}"}}, {"text": "parent done"})
        body = chat_body(f"delegate {parent}", tools=None, model=OPENAI_MODEL)
        owner = _owner()
        live = LiveChat(api, MAIN_AGENT_ID, body, headers=owner)
        root_call_id = live.wait_type("start")["call_id"]
        # Sub-agent output isn't forwarded to the parent stream: the provider log shows it streaming.
        poll(lambda: served_step(provider, child, 0), bool, what="sub-agent streaming its slow answer")
        assert root_call_id in api.get("/cancel/active-calls", headers=owner).json()["active_calls"]

        # The run waits on the sub-agent, so the first request starts a stop job (``cancellation_requested``,
        # retryable) that drains it; repeating the same request reports the settled cancellation.
        def cancel() -> dict:
            response = api.post(
                "/cancel/conversation-message",
                json={"conversation_id": live.conversation_id, "message_id": body["message_id"]},
                headers=owner,
            )
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["fully_cancelled"] or (result["retryable"] and result["cancellation_receipt"]["stop_job_id"])
            return result

        settled = poll(cancel, lambda result: result["fully_cancelled"], what="the sub-agent subtree cancelled")
        assert settled["status"] == "cancelled", settled
        _assert_cancelled(live, api, owner)
        # The parent never got a sub-agent result to continue from.
        assert not served_step(provider, parent, 1)
        assert root_call_id not in api.get("/cancel/active-calls", headers=owner).json()["active_calls"]
        api.delete(f"/conversations/{live.conversation_id}", headers=owner)


def test_cancel_by_call_id_resolves_the_run(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if cancelling by the root call id doesn't cancel the durable conversation run."""
    owner = _owner()
    body = chat_body(f"go {script(provider, SLOW)}", tools=[MAIN_AGENT_TOOL], model=OPENAI_MODEL)
    live = LiveChat(api, MAIN_AGENT_ID, body, headers=owner)
    run_id = live.run_id
    root_call_id = live.wait_type("start")["call_id"]
    live.wait_for(lambda e: e["type"] == "delta" and e.get("content") == "slow ", what="first slow chunk")

    response = api.post(f"/cancel/{root_call_id}", headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["call_id"] == root_call_id and response.json()["run_id"] == run_id
    _assert_cancelled(live, api, owner)
    assert api.post(f"/cancel/{uuid.uuid4().hex}", headers=owner).status_code == 404
    api.delete(f"/conversations/{live.conversation_id}", headers=owner)


# --------------------------------------------------------------------------- WF:control/cancel-background-task
def _background_task(api: httpx.Client, provider: httpx.Client, agent_name: str, child_steps: list[dict]) -> tuple:
    child = script(provider, *child_steps)
    parent = script(
        provider,
        {"tool": agent_name, "arguments": {"message": f"work {child}", "blocking": False}},
        {"text": "STACK_E2E_STARTED {tool_output}"},
    )
    live = LiveChat(api, MAIN_AGENT_ID, chat_body(f"background {parent}", tools=None, model=OPENAI_MODEL))
    events = live.join()
    result = root_end(events)["result"]
    assert "STACK_E2E_STARTED" in result and "error" not in result.lower(), result
    tasks = poll(
        lambda: api.get("/batches/sub-agent-tasks").json()["tasks"],
        lambda rows: any(row["conversation_id"] == live.conversation_id for row in rows),
        what="background task listed",
    )
    [task] = [row for row in tasks if row["conversation_id"] == live.conversation_id]
    return live.conversation_id, task


def _task(api: httpx.Client, task_id: str) -> dict:
    [task] = [row for row in api.get("/batches/sub-agent-tasks").json()["tasks"] if row["task_id"] == task_id]
    return task


def test_cancel_background_task_running_then_completed_conflict(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a running background sub-agent can't be cancelled, or a finished one isn't a 409 with its status."""
    with scripted_subagent(api, tools=["calculator"]) as sub_agent_id:
        name = api.get(f"/agents/{sub_agent_id}").json()["name"]

        conversation_id, task = _background_task(api, provider, name, [SLOW])
        conversations.append(conversation_id)
        poll(lambda: _task(api, task["task_id"])["status"], lambda s: s == "running", what="task running")
        intruder = api.post(f"/cancel/background-task/{task['task_id']}", headers=new_user())
        assert intruder.status_code in {403, 404}, intruder.text
        response = api.post(f"/cancel/background-task/{task['task_id']}")
        assert response.status_code == 200, response.text
        assert response.json()["status"] in {"cancellation_requested", "cancelled"}
        poll(
            lambda: _task(api, task["task_id"])["status"], lambda s: s == "cancelled", what="task cancelled", timeout=60
        )

        conversation_id, task = _background_task(api, provider, name, [{"text": "STACK_E2E_BG_DONE"}])
        conversations.append(conversation_id)
        poll(lambda: _task(api, task["task_id"])["status"], lambda s: s == "completed", what="task completed")
        conflict = api.post(f"/cancel/background-task/{task['task_id']}")
        assert conflict.status_code == 409, conflict.text
        assert "already completed" in conflict.json()["detail"]

    missing = api.post(f"/cancel/background-task/job_{uuid.uuid4().hex}")
    assert missing.status_code == 404, missing.text


# --------------------------------------------------------------------------- WF:control/approve-tool-call
def _pending_approval(api: httpx.Client, live: LiveChat) -> dict:
    required = live.wait_type("approval_required", timeout=60)
    pending = api.get("/approvals/pending", params={"tool_name": "calculator"})
    assert pending.status_code == 200, pending.text
    [approval] = [a for a in pending.json()["approvals"] if a["id"] == required["content"]["id"]]
    assert approval["status"] == "pending" and approval["conversation_id"] == live.conversation_id
    return approval


def test_approve_with_modified_arguments_deny_and_bulk_respond(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if an approval-gated tool runs without approval, ignores modified args, runs when denied,
    lets a non-owner see or answer the request, or bulk-respond doesn't report already-processed items."""
    with scripted_subagent(api, tools=["calculator"]) as agent_id:
        _require_approval(api, agent_id, "calculator", 300)

        # Approve with modified arguments: the tool runs with 10 * 5, not 2 + 3.
        live = LiveChat(
            api, agent_id, chat_body(f"add {script(provider, ADD_2_3, {'text': 'R {tool_output}'})}", tools=None)
        )
        conversations.append(live.conversation_id)
        approval = _pending_approval(api, live)
        assert approval["arguments"] == {"number1": 2.0, "number2": 3.0, "operator": "+"}
        intruder = new_user()
        assert api.get(f"/approvals/{approval['id']}", headers=intruder).status_code == 403
        denied = api.post(f"/approvals/{approval['id']}/respond", json={"status": "approved"}, headers=intruder)
        assert denied.status_code == 403, denied.text
        assert not live.finished
        response = api.post(
            f"/approvals/{approval['id']}/respond",
            json={"status": "approved", "modified_arguments": {"number1": 10, "number2": 5, "operator": "*"}},
        )
        assert response.status_code == 200, response.text
        assert response.json()["delivery"] == "applied"
        live.join()
        assert root_end(live.events)["result"] == 'R "Result: 50"'
        assert "approval_approved" in live.types()
        assert api.get(f"/approvals/{approval['id']}").json()["status"] == "approved"
        again = api.post(f"/approvals/{approval['id']}/respond", json={"status": "denied"})
        assert again.status_code == 409, again.text

        # Deny: the tool never runs and the model is told so.
        live = LiveChat(
            api, agent_id, chat_body(f"add {script(provider, ADD_2_3, {'text': 'R {tool_output}'})}", tools=None)
        )
        conversations.append(live.conversation_id)
        approval = _pending_approval(api, live)
        response = api.post(f"/approvals/{approval['id']}/respond", json={"status": "denied", "reason": "no"})
        assert response.status_code == 200, response.text
        live.join()
        result = root_end(live.events)["result"]
        assert "Result:" not in result and "den" in result.lower(), result
        assert "approval_denied" in live.types()

        # Bulk respond: one pending item is applied, the already-processed one is reported as such.
        live = LiveChat(
            api, agent_id, chat_body(f"add {script(provider, ADD_2_3, {'text': 'R {tool_output}'})}", tools=None)
        )
        conversations.append(live.conversation_id)
        pending = _pending_approval(api, live)
        bulk = api.post(
            "/approvals/bulk-respond", json={"approval_ids": [pending["id"], approval["id"]], "status": "approved"}
        )
        assert bulk.status_code == 200, bulk.text
        results = {row["approval_id"]: row for row in bulk.json()["results"]}
        assert results[pending["id"]]["success"] is True
        assert results[approval["id"]]["success"] is False and "already processed" in results[approval["id"]]["error"]
        assert bulk.json()["successful"] == 1 and bulk.json()["failed"] == 1
        live.join()
        assert root_end(live.events)["result"] == 'R "Result: 5"'


# --------------------------------------------------------------------------- WF:control/approval-timeout
def test_unanswered_approval_times_out_and_the_tool_does_not_run(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if an unanswered approval doesn't show as expiring soon, doesn't time out, or the tool runs anyway."""
    with scripted_subagent(api, tools=["calculator"]) as agent_id:
        _require_approval(api, agent_id, "calculator", 30)  # the smallest timeout the API accepts
        live = LiveChat(
            api, agent_id, chat_body(f"add {script(provider, ADD_2_3, {'text': 'R {tool_output}'})}", tools=None)
        )
        conversations.append(live.conversation_id)
        approval = _pending_approval(api, live)
        assert approval["timeout_seconds"] == 30 and approval["expires_at"]

        summary = api.get("/approvals/dashboard/summary")
        assert summary.status_code == 200, summary.text
        assert summary.json()["total_pending"] >= 1 and summary.json()["expiring_soon"] >= 1

        live.join(timeout=90)
        result = root_end(live.events)["result"]
        assert '"executed": false' in result and '"terminal_outcome": "approval_timeout"' in result, result
        assert api.get(f"/approvals/{approval['id']}").json()["status"] == "timeout"
        late = api.post(f"/approvals/{approval['id']}/respond", json={"status": "approved"})
        assert late.status_code == 409, late.text
        assert approval["id"] not in [a["id"] for a in api.get("/approvals/pending").json()["approvals"]]
        # ``POST /approvals/cleanup-expired`` was removed from main (#2667); the API lifespan sweeps expiries.


# --------------------------------------------------------------------------- WF:control/answer-agent-question
def test_answering_an_agent_question_resumes_the_run_with_the_answer(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if the question isn't streamed or persisted, a non-owner can answer it, or the answer never reaches
    the model.

    ``ask_question`` is non-blocking on main: the asking turn ends with the question pending, and the answer is
    recorded as a ``question_answered`` event that wakes the agent in a follow-up turn carrying the answer.
    """
    question = {
        "id": "colour",
        "prompt": "Pick a colour",
        "options": [{"id": "red", "label": "Red"}, {"id": "blue", "label": "Blue"}],
    }
    # A sub-agent on the scripted model, so the follow-up turn (which runs on the agent's own model) is scripted.
    with scripted_subagent(api, tools=["ask_question"]) as agent_id:
        marker = script(
            provider,
            {"tool": "ask_question", "arguments": {"questions": [question]}},
            {"text": "ANSWER {tool_output} {user_text}"},
        )
        live = LiveChat(api, agent_id, chat_body(f"ask me {marker}", tools=None))
        conversations.append(live.conversation_id)
        asked = live.wait_type("question_required", timeout=60)["content"]
        assert asked["questions"][0]["prompt"] == "Pick a colour"
        assert [o["id"] for o in asked["questions"][0]["options"]] == ["red", "blue"]
        # The asking turn doesn't wait: it ends with the question pending.
        result = root_end(live.join())["result"]
        assert result.startswith("ANSWER ") and '"status": "pending"' in result, result

        intruder = api.post(
            f"/questions/{asked['id']}/respond", json={"answers": {"colour": "red"}}, headers=new_user()
        )
        assert intruder.status_code in {403, 404}, intruder.text

        response = api.post(f"/questions/{asked['id']}/respond", json={"answers": {"colour": "blue"}})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "answered"
        again = api.post(f"/questions/{asked['id']}/respond", json={"answers": {"colour": "red"}})
        assert again.status_code == 404, again.text

        # The answer is recorded in the timeline and a follow-up turn hands it to the model.
        def follow_up(timeline: list[dict]) -> list[dict]:
            events = [i for i, m in enumerate(timeline) if m["type"] == "event" and m["content"] == "Question answered"]
            return [m for m in timeline[events[0] :] if m.get("role") == "assistant"] if events else []

        timeline = poll(
            lambda: _timeline(api, live.conversation_id),
            lambda rows: bool(follow_up(rows)),
            what="the follow-up turn after the answer",
        )
        [answered] = follow_up(timeline)
        assert answered["content"].startswith("ANSWER ") and "Answer: Blue" in answered["content"], answered
        assert "Red" not in answered["content"].split("Answer:", 1)[1], answered
