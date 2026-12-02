"""Conversations & history (Bugspray area ``conversations``) against the live stack.

Each test acts as its own dev-bypass user (``snc-userid``) so listings, counts
and search see only that test's conversations.
"""

from __future__ import annotations

import json
import time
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
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, echo_token

pytestmark = [pytest.mark.stack, pytest.mark.live]


def _create(api: httpx.Client, user: dict, **fields) -> dict:
    response = api.post(
        "/conversations", json={"agent_id": MAIN_AGENT_ID, "origin_type": "user_chat", **fields}, headers=user
    )
    assert response.status_code == 200, response.text
    return response.json()


def _turn(api: httpx.Client, user: dict, conversation_id: str | None, message: str, **extra) -> LiveChat:
    live = LiveChat(
        api, MAIN_AGENT_ID, chat_body(message, tools=[], conversation_id=conversation_id, **extra), headers=user
    )
    live.join()
    return live


def _user_id(api: httpx.Client, user: dict) -> str:
    """Canonical principal id of a dev-bypass user (the owner id of a conversation it creates)."""
    conversation = _create(api, user, title="identity probe")["conversation"]
    api.delete(f"/conversations/{conversation['id']}", headers=user)
    return conversation["owner_user_id"]


def _timeline(api: httpx.Client, conversation_id: str, user: dict | None = None) -> list[dict]:
    response = api.get(f"/conversations/{conversation_id}/timeline", headers=user or {})
    assert response.status_code == 200, response.text
    return response.json()["messages"]


def _listed(api: httpx.Client, user: dict, **params) -> list[str]:
    response = api.get("/conversations", params=params, headers=user)
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()["conversations"]]


# --------------------------------------------------------------------------- WF:conversations/list-and-search
def test_list_paginate_count_and_search_conversations(api: httpx.Client) -> None:
    """Fails if create doesn't dedupe retries, pages skip/repeat rows or ignore last-message order,
    or counts/search leak another user's conversations."""
    user, other = new_user(), new_user()
    word = f"zebra{uuid.uuid4().hex[:8]}"
    origin_id = f"stack-e2e-{uuid.uuid4().hex}"
    first = _create(api, user, title=f"first {word}", origin_id=origin_id)
    assert first["created"] is True
    retry = _create(api, user, title=f"first {word}", origin_id=origin_id)
    assert retry["created"] is False and retry["conversation"]["id"] == first["conversation"]["id"]
    ids = [first["conversation"]["id"]] + [_create(api, user, title=f"other {i}")["conversation"]["id"] for i in (2, 3)]
    _create(api, other, title=f"not yours {word}")

    # A new message moves the oldest conversation to the top.
    _turn(api, user, ids[0], f"STACK_E2E_ECHO {echo_token()}")

    page = api.get("/conversations", params={"limit": 2}, headers=user)
    assert page.status_code == 200, page.text
    first_page = page.json()
    assert len(first_page["conversations"]) == 2 and first_page["next_cursor"], first_page
    second = api.get("/conversations", params={"limit": 2, "cursor": first_page["next_cursor"]}, headers=user)
    assert second.status_code == 200, second.text
    listed = [row["id"] for row in first_page["conversations"] + second.json()["conversations"]]
    assert sorted(listed) == sorted(ids), listed
    assert listed[0] == ids[0], listed
    assert not second.json().get("next_cursor")

    counts = api.get("/conversations/counts", headers=user)
    assert counts.status_code == 200, counts.text
    assert counts.json()["all"] == 3, counts.json()
    assert api.get("/conversations/counts", headers=other).json()["all"] == 1

    found = api.get("/conversations/search", params={"q": word}, headers=user)
    assert found.status_code == 200, found.text
    assert [row["id"] for row in found.json()["conversations"]] == [ids[0]]
    assert [
        row["title"]
        for row in api.get("/conversations/search", params={"q": word}, headers=other).json()["conversations"]
    ] == [f"not yours {word}"]

    for bad in ("not-a-cursor", "e30"):
        rejected = api.get("/conversations", params={"cursor": bad}, headers=user)
        assert rejected.status_code in {400, 422}, rejected.text


# --------------------------------------------------------------------------- WF:conversations/view-timeline
def test_timeline_messages_and_info_agree_with_tool_and_approval_parts(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if timeline, messages and info disagree, or the approval and tool parts aren't in sequence order."""
    with scripted_subagent(api, tools=["calculator"]) as agent_id:
        [tool_id] = [row["id"] for row in api.get(f"/agents/{agent_id}/tools").json() if row["name"] == "calculator"]
        assert api.put(f"/agents/{agent_id}/tools/{tool_id}", json={"approval_required": True}).status_code == 200
        marker = script(
            provider,
            {"tool": "calculator", "arguments": {"number1": 2, "number2": 3, "operator": "+"}},
            {"text": "R {tool_output}"},
        )
        live = LiveChat(api, agent_id, chat_body(f"add {marker}", tools=None))
        conversation_id = live.conversation_id
        conversations.append(conversation_id)
        approval = live.wait_type("approval_required")["content"]
        assert api.post(f"/approvals/{approval['id']}/respond", json={"status": "approved"}).status_code == 200
        live.join()
        token = echo_token()
        live = LiveChat(
            api, agent_id, chat_body(f"STACK_E2E_ECHO {token}", tools=None, conversation_id=conversation_id)
        )
        live.join()

    metadata = api.get(f"/conversations/{conversation_id}")
    assert metadata.status_code == 200, metadata.text
    assert metadata.json()["id"] == conversation_id

    timeline = _timeline(api, conversation_id)
    rows = [(m["role"], m["content"]) for m in timeline if m["type"] == "message"]
    assert rows == [
        ("user", f"add {marker}"),
        ("assistant", 'R "Result: 5"'),
        ("user", f"STACK_E2E_ECHO {token}"),
        ("assistant", f"STACK_E2E_REPLY {token}"),
    ], rows
    seqs = [m["seq"] for m in timeline]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs), seqs

    messages = api.get(f"/conversations/{conversation_id}/messages")
    assert messages.status_code == 200, messages.text
    assert [(m["id"], m["role"], m["content"]) for m in messages.json()["messages"]] == [
        (m["id"], m["role"], m["content"]) for m in timeline if m["type"] == "message"
    ]
    assert messages.json()["total"] == 4

    info = api.get(f"/conversations/{conversation_id}/info")
    assert info.status_code == 200, info.text
    assert info.json()["conversation_id"] == conversation_id
    assert info.json()["message_count"] == 4 and info.json()["tool_call_count"] == 1, info.json()

    # The approved tool call lives inside the first answer, ordered by seq, before the final text.
    events = timeline[1]["unifiedEvents"]
    event_seqs = [e["seq"] for e in events]
    assert event_seqs == sorted(event_seqs), event_seqs
    kinds = [e["type"] for e in events]
    tool_end = next(e for e in events if e["type"] == "end" and e.get("parent_call_id"))
    assert tool_end["content"]["result"] == "Result: 5"
    required = kinds.index("approval_required")
    assert kinds.index("approval_approved") > required
    assert events[required]["content"]["call_id"] == tool_end["call_id"]
    final_text = max(i for i, e in enumerate(events) if e["type"] == "delta")
    assert required < final_text and events.index(tool_end) < final_text, kinds


# --------------------------------------------------------------------------- WF:conversations/manage-conversation
def test_rename_feedback_regenerate_and_delete(api: httpx.Client) -> None:
    """Fails if rename, part feedback, regenerate replacement, message delete or conversation delete misbehave."""
    user = new_user()
    first, second = echo_token(), echo_token()
    conversation_id = _turn(api, user, None, f"STACK_E2E_ECHO {first}").conversation_id
    _turn(api, user, conversation_id, f"STACK_E2E_ECHO {second}")

    title = f"Renamed {uuid.uuid4().hex[:6]}"
    renamed = api.patch(f"/conversations/{conversation_id}", json={"title": title}, headers=user)
    assert renamed.status_code == 200, renamed.text
    assert api.get(f"/conversations/{conversation_id}", headers=user).json()["title"] == title

    timeline = _timeline(api, conversation_id, user)
    user_parts = [m for m in timeline if m.get("role") == "user"]
    answers = [m for m in timeline if m.get("role") == "assistant"]
    feedback = api.patch(
        f"/conversations/{conversation_id}/parts/{answers[-1]['id']}/feedback",
        json={"feedback": "thumbs_down"},
        headers=user,
    )
    assert feedback.status_code == 200, feedback.text
    assert feedback.json()["feedback"] == "thumbs_down"
    stored = [m for m in _timeline(api, conversation_id, user) if m["id"] == answers[-1]["id"]]
    assert stored and json.dumps(stored[0]).count("thumbs_down") >= 1, stored

    # Regenerate the last answer: the previous answer is replaced and a new one takes its place.
    regenerated = _turn(
        api,
        user,
        conversation_id,
        f"STACK_E2E_ECHO {second}",
        regenerate_after_user_part_id=user_parts[-1]["id"],
    )
    assert f"STACK_E2E_REPLY {second}" in root_end(regenerated.events)["result"]
    after = _timeline(api, conversation_id, user)
    assert answers[-1]["id"] not in [m["id"] for m in after], after
    assert [m["content"] for m in after if m.get("role") == "assistant"] == [
        f"STACK_E2E_REPLY {first}",
        f"STACK_E2E_REPLY {second}",
    ]

    # Delete from the second user message on: only the first exchange remains.
    second_user = [m for m in after if m.get("role") == "user"][-1]
    deleted = api.delete(f"/conversations/{conversation_id}/parts/{second_user['id']}", headers=user)
    assert deleted.status_code in {200, 204}, deleted.text
    remaining = [(m["role"], m["content"]) for m in _timeline(api, conversation_id, user) if m["type"] == "message"]
    assert remaining == [("user", f"STACK_E2E_ECHO {first}"), ("assistant", f"STACK_E2E_REPLY {first}")], remaining

    assert api.delete(f"/conversations/{conversation_id}", headers=user).status_code == 204
    assert conversation_id not in _listed(api, user)
    assert api.get(f"/conversations/{conversation_id}", headers=user).status_code == 404


# --------------------------------------------------------------------------- WF:conversations/share-and-access
def test_grant_lets_a_user_read_and_revoke_removes_access(api: httpx.Client) -> None:
    """Fails if a grant doesn't let the grantee read, revoke doesn't remove access, or a stranger gets in."""
    owner, grantee, stranger = new_user(), new_user(), new_user()
    token = echo_token()
    conversation_id = _turn(api, owner, None, f"STACK_E2E_ECHO {token}").conversation_id
    try:
        assert api.get(f"/conversations/{conversation_id}", headers=grantee).status_code == 404

        grant = api.put(
            f"/conversations/{conversation_id}/grants",
            json={"grantee_type": "user", "grantee_id": _user_id(api, grantee), "access_level": "viewer"},
            headers=owner,
        )
        assert grant.status_code == 200, grant.text
        grant_id = grant.json()["id"]
        grants = api.get(f"/conversations/{conversation_id}/grants", headers=owner).json()["grants"]
        assert grant_id in [row["id"] for row in grants]
        assert api.get(f"/conversations/{conversation_id}/grants", headers=grantee).status_code in {403, 404}

        assert api.get(f"/conversations/{conversation_id}", headers=grantee).status_code == 200
        shared = [m["content"] for m in _timeline(api, conversation_id, grantee) if m["type"] == "message"]
        assert shared == [f"STACK_E2E_ECHO {token}", f"STACK_E2E_REPLY {token}"]
        # A viewer may read but not rename.
        assert api.patch(f"/conversations/{conversation_id}", json={"title": "x"}, headers=grantee).status_code in {
            403,
            404,
        }

        revoked = api.delete(f"/conversations/{conversation_id}/grants/{grant_id}", headers=owner)
        assert revoked.status_code == 204, revoked.text
        for path in (f"/conversations/{conversation_id}", f"/conversations/{conversation_id}/timeline"):
            assert api.get(path, headers=grantee).status_code in {403, 404}, path

        assert api.get(f"/conversations/{conversation_id}/info", headers=stranger).status_code in {403, 404}
        assert api.get(f"/conversations/{conversation_id}/stream", headers=stranger).status_code in {403, 404}
        compress = api.post(f"/agents/{MAIN_AGENT_ID}/conversations/{conversation_id}/compress", headers=stranger)
        assert compress.status_code in {403, 404}, compress.text
        assert api.get(f"/conversations/{conversation_id}/info", headers=owner).status_code == 200
    finally:
        api.delete(f"/conversations/{conversation_id}", headers=owner)


# --------------------------------------------------------------------------- WF:conversations/follow-live-run
def _stream(api: httpx.Client, conversation_id: str, *, stop_after: int | None) -> list[dict]:
    """Read ``/stream`` events; disconnect after ``stop_after`` events, else read to completion."""
    events: list[dict] = []
    with api.stream("GET", f"/conversations/{conversation_id}/stream", params={"poll_interval": 0.2}) as response:
        assert response.status_code == 200, response.read()
        assert response.headers["content-type"].startswith("text/event-stream")
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            events.append(json.loads(line.removeprefix("data: ")))
            if stop_after is not None and len(events) >= stop_after:
                break
            if events[-1]["type"] == "conversation_stream_complete":
                break
    return events


def _content(event: dict) -> str:
    return json.dumps(event["content"])


def test_viewer_detaches_and_reattaches_to_a_live_run_without_cancelling_it(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if attaching doesn't replay the running turn, detaching cancels it, or re-attaching misses the end."""
    words = [f"w{i}x{uuid.uuid4().hex[:4]}" for i in range(16)]
    marker = script(provider, {"text": " ".join(words), "chunks": 16, "delay": 0.5})
    live = LiveChat(api, MAIN_AGENT_ID, chat_body(f"live {marker}", tools=[MAIN_AGENT_TOOL], model=OPENAI_MODEL))
    conversation_id = live.conversation_id
    conversations.append(conversation_id)
    root_call_id = live.wait_type("start")["call_id"]
    poll(lambda: served_step(provider, marker, 0), bool, what="slow answer streaming")

    # First viewer: a durable snapshot of the running turn, then live updates; it leaves mid-run.
    first = _stream(api, conversation_id, stop_after=2)
    snapshot, update = first
    assert snapshot["type"] == "conversation_snapshot" and snapshot["conversation_id"] == conversation_id
    assert f"live {marker}" in _content(snapshot)
    assert snapshot["content"]["conversation"]["has_active_generation"] is True
    assert snapshot["content"]["active_run_ids"], snapshot["content"]
    assert update["type"] == "conversation_update"
    assert words[-1] not in _content(snapshot) + _content(update)

    # The observer went away; the run keeps going.
    time.sleep(1)
    assert not live.finished
    assert root_call_id in api.get("/cancel/active-calls").json()["active_calls"]

    # Re-attach: snapshot, the remaining updates, then completion with the whole answer.
    resumed = _stream(api, conversation_id, stop_after=None)
    kinds = [e["type"] for e in resumed]
    assert kinds[0] == "conversation_snapshot" and kinds[-1] == "conversation_stream_complete", kinds
    assert "conversation_update" in kinds
    assert words[-1] not in _content(resumed[0])
    updates = [e for e in resumed if e["type"] == "conversation_update"]
    assert any(" ".join(words) in _content(e) for e in updates), "re-attached viewer never saw the finished answer"
    assert live.finished or live.join()

    events = live.join()
    assert root_end(events)["result"] == " ".join(words)
    assert "run_cancelled" not in live.types()
