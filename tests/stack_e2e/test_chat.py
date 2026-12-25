"""Agent chat and streaming workflows against the disposable stack (WF:chat/*).

Every model call is answered by ``fake_llm_provider.py``; scripted steps (``fake_llm_scripts.py``)
make the model call a sub-agent, fail mid-stream or hold a stream open.
"""

from __future__ import annotations

import threading
import uuid

import httpx
import pytest

from tests.stack_e2e.control_helpers import MAIN_AGENT_TOOL, OPENAI_MODEL
from tests.stack_e2e.platform_helpers import (
    accepted_conversation,
    new_user,
    provider_requests,
    root_end,
    script,
    stream_chat,
)
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, echo_token, root_text
from tests.stack_e2e.tools_helpers import subagent_body, tool_id

pytestmark = [pytest.mark.stack, pytest.mark.live]

# agentflow_core/utils/sse.py default MAX_SSE_CONNECTIONS_PER_USER (the stack does not override it).
STREAMS_PER_USER = 10


# --------------------------------------------------------------------------- WF:chat/chat-sse-stream
def test_streamed_turns_are_ordered_persisted_and_continue_the_conversation(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if the SSE stream is out of order or unterminated, or the timeline/follow-up lose the history."""
    agents = api.get("/agents")
    assert agents.status_code == 200, agents.text
    assert MAIN_AGENT_ID in agents.text

    first, second = echo_token(), echo_token()
    marker = script(provider, {"text": f"FIRST_REPLY {first}", "chunks": 2})
    response, events = stream_chat(api, MAIN_AGENT_ID, marker, tools=[MAIN_AGENT_TOOL], model=OPENAI_MODEL)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    conversation_id = accepted_conversation(events)
    conversations.append(conversation_id)
    kinds = [event["type"] for event in events]
    assert "error" not in kinds, events
    assert kinds[0] == "stream_accepted" and kinds[-1] == "end", kinds
    assert kinds.index("stream_run_started") < kinds.index("start") < kinds.index("end")
    # Preparation progress and the agent run each number their events from the start.
    run = events[kinds.index("start") :]
    assert [event["seq"] for event in run] == sorted(event["seq"] for event in run), run
    deltas, result = root_text(events)
    assert deltas == result == f"FIRST_REPLY {first}"

    timeline = api.get(f"/conversations/{conversation_id}/timeline")
    assert timeline.status_code == 200, timeline.text
    messages = [(row["role"], row["content"]) for row in timeline.json()["messages"] if row["type"] == "message"]
    assert messages == [("user", marker), ("assistant", f"FIRST_REPLY {first}")], messages

    response, events = stream_chat(
        api,
        MAIN_AGENT_ID,
        f"STACK_E2E_ECHO {second}",
        tools=[MAIN_AGENT_TOOL],
        conversation_id=conversation_id,
        model=OPENAI_MODEL,
    )
    assert response.status_code == 200, response.text
    assert accepted_conversation(events) == conversation_id
    assert root_end(events)["result"] == f"STACK_E2E_REPLY {second}"
    # The follow-up reached the model carrying the first turn's answer as history.
    # The logged text is the user text's tail, which turn reminders can push the token out of: match the reply.
    [follow_up] = [
        entry
        for entry in provider.get("/__e2e/requests").json()["requests"]
        if entry["api"] == "responses" and entry["answer"] == f"STACK_E2E_REPLY {second}"
    ]
    assert follow_up["history"] == [f"FIRST_REPLY {first}"], follow_up
    timeline = api.get(f"/conversations/{conversation_id}/timeline").json()
    roles = [row["role"] for row in timeline["messages"] if row["type"] == "message"]
    assert roles == ["user", "assistant", "user", "assistant"], roles
    llm_view = api.get(f"/conversations/{conversation_id}/llm-format")
    assert llm_view.status_code == 200, llm_view.text
    history = [(row["role"], row["content"]) for row in llm_view.json()["final_state"]["messages"]]
    assert [role for role, _ in history] == ["user", "assistant", "user", "assistant"], history
    assert marker in history[0][1] and history[1][1] == f"FIRST_REPLY {first}" and second in history[2][1]


# --------------------------------------------------------------------------- WF:chat/chat-stream-failure
def test_mid_stream_provider_failure_is_streamed_and_persisted_as_partial(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a provider dropping the stream mid-answer isn't surfaced as an SSE error or its partial isn't kept."""
    marker = script(provider, {"text": "PARTIAL_ONE PARTIAL_TWO PARTIAL_THREE", "chunks": 3, "fail_after_chunks": 2})
    response, events = stream_chat(api, MAIN_AGENT_ID, marker, tools=[MAIN_AGENT_TOOL], model=OPENAI_MODEL)
    assert response.status_code == 200, response.text
    conversation_id = accepted_conversation(events)
    conversations.append(conversation_id)

    errors = [event for event in events if event["type"] == "error" and not event.get("parent_call_id")]
    assert len(errors) == 1 and events[-1] is errors[0], [event["type"] for event in events]
    error = errors[0]["content"]
    # The client sees the error class and a generic message, never the provider's raw transport error.
    assert error["error_type"] == "RemoteProtocolError" and error["error_category"] == "internal_error", error
    assert "incomplete chunked read" not in error["error_message"], error
    assert not [event for event in events if event["type"] == "end" and not event.get("parent_call_id")]

    timeline = api.get(f"/conversations/{conversation_id}/timeline")
    assert timeline.status_code == 200, timeline.text
    body = timeline.json()
    assert body["conversation"]["latest_run_status"] == "failed"
    [partial] = [row for row in body["messages"] if row["type"] == "message" and row["role"] == "assistant"]
    assert partial["content"].startswith("PARTIAL_ONE PARTIAL_TWO")
    assert "PARTIAL_THREE" not in partial["content"]
    metadata = partial["metadata"]
    assert metadata["partial"] is True and metadata["is_error"] is True
    assert metadata["stream_state"] == "failed_partial"
    # The stored partial keeps the provider's diagnostic for operators.
    assert metadata["error_type"] == "RemoteProtocolError" and "incomplete chunked read" in metadata["error_message"]

    assert api.get(f"/conversations/{conversation_id}/timeline", headers=new_user()).status_code == 404


# --------------------------------------------------------------------------- WF:chat/chat-capacity-limit
def test_streams_over_the_per_user_capacity_are_refused_until_a_slot_frees(
    api: httpx.Client, provider: httpx.Client, core_url: str
) -> None:
    """Fails if a stream over the per-user cap is admitted or leaves state behind, or a freed slot isn't reusable."""
    user = new_user()
    statuses: list[int] = []
    opened = threading.Barrier(STREAMS_PER_USER + 1)
    conversation_ids: list[str] = []

    def hold() -> None:
        # Three deltas four seconds apart keep each stream open for ~12 s.
        marker = script(provider, {"text": "HELD STREAM REPLY", "chunks": 3, "delay": 4})
        body = {
            "message": marker,
            "message_id": f"up_{uuid.uuid4().hex}",
            "stream": True,
            "selected_tools": [MAIN_AGENT_TOOL],
            "model": OPENAI_MODEL,
        }
        with (
            httpx.Client(base_url=f"{core_url}/api/v1", timeout=120) as client,
            client.stream("POST", f"/agents/{MAIN_AGENT_ID}/chat", json=body, headers=user) as response,
        ):
            statuses.append(response.status_code)
            lines = response.iter_lines()
            for line in lines:
                if line.startswith("data: ") and "stream_accepted" in line:
                    conversation_ids.append(line.split('"conversation_id":"')[1].split('"')[0])
                    break
            opened.wait(timeout=60)
            for _ in lines:
                pass

    holders = [threading.Thread(target=hold, daemon=True) for _ in range(STREAMS_PER_USER)]
    for holder in holders:
        holder.start()
    try:
        opened.wait(timeout=60)
        assert statuses == [200] * STREAMS_PER_USER, statuses
        before = {row["id"] for row in api.get("/conversations", headers=user).json()["conversations"]}

        token = echo_token()
        refused, _ = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {token}", headers=user)
        assert refused.status_code == 503, refused.text
        refusal = refused.json()
        assert refusal["code"] == "stream_capacity_exhausted", refusal
        assert refusal["message"] == refusal["detail"] == "Server at streaming capacity", refusal
        assert refused.headers["retry-after"] == "1"
        after = {row["id"] for row in api.get("/conversations", headers=user).json()["conversations"]}
        assert after == before, "the refused stream created a conversation"
        assert provider_requests(provider, token) == [], "the refused stream reached the model"
        replies = [e for e in provider.get("/__e2e/requests").json()["requests"] if token in e["answer"]]
        assert replies == [], "the refused stream reached the model"

        # Another user of the tenant is not bound by this user's cap.
        other, events = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {echo_token()}", headers=new_user())
        assert other.status_code == 200, other.text
        api.delete(f"/conversations/{accepted_conversation(events)}")
    finally:
        for holder in holders:
            holder.join(timeout=120)

    token = echo_token()
    response, events = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {token}", headers=user)
    assert response.status_code == 200, response.text
    assert root_end(events)["result"] == f"STACK_E2E_REPLY {token}"
    for conversation_id in [*conversation_ids, accepted_conversation(events)]:
        api.delete(f"/conversations/{conversation_id}", headers=user)


# --------------------------------------------------------------------------- WF:chat/subagent-delegation
def test_main_agent_delegates_to_a_subagent_that_continues_across_rounds(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if delegation doesn't stream nested sub-agent events, persist its scoped history, or continue it later."""
    name = f"StackE2EDelegate{uuid.uuid4().hex[:8]}"
    created = api.post(
        "/agents",
        json=subagent_body(
            name,
            description="Disposable stack E2E delegate",
            # A tool makes the delegate's own model requests scriptable.
            tool_ids=[tool_id(api, "calculator")],
        ),
    )
    assert created.status_code == 201, created.text
    subagent_id = created.json()["id"]
    try:
        # Round 1: the main agent delegates; the delegate answers from its own script.
        delegate_round_one = script(provider, {"text": "DELEGATE_ROUND_ONE"})
        main_round_one = script(
            provider,
            {"tool": name, "arguments": {"message": f"first task {delegate_round_one}"}},
            {"text": "MAIN_DONE {tool_output}"},
        )
        response, events = stream_chat(
            api, MAIN_AGENT_ID, f"delegate {main_round_one}", tools=[name], model=OPENAI_MODEL
        )
        assert response.status_code == 200, response.text
        conversation_id = accepted_conversation(events)
        conversations.append(conversation_id)
        assert root_end(events)["result"] == 'MAIN_DONE "DELEGATE_ROUND_ONE"'
        root_call = root_end_call_id(events)
        nested = [event for event in events if event.get("parent_call_id") == root_call]
        assert nested, "no sub-agent events nested under the main agent"
        phases = [event["content"].get("phase") for event in nested if isinstance(event.get("content"), dict)]
        # Input preparation and thinking phases may sit between these; the lifecycle order is what matters.
        assert phases[0] == "preparing" and phases[-1] == "completed", phases
        assert "running" in phases and phases.index("running") < len(phases) - 1, phases

        # Round 2, a later user turn: the delegate continues its own scoped history.
        token = echo_token()
        main_round_two = script(
            provider,
            {"tool": name, "arguments": {"message": f"STACK_E2E_ECHO {token}"}},
            {"text": "MAIN_DONE {tool_output}"},
        )
        response, events = stream_chat(
            api,
            MAIN_AGENT_ID,
            f"again {main_round_two}",
            tools=[name],
            conversation_id=conversation_id,
            model=OPENAI_MODEL,
        )
        assert response.status_code == 200, response.text
        assert root_end(events)["result"] == f'MAIN_DONE "STACK_E2E_REPLY {token}"'
        [delegate_call] = [
            entry
            for entry in provider.get("/__e2e/requests").json()["requests"]
            if entry["api"] == "responses" and entry["answer"] == f"STACK_E2E_REPLY {token}"
        ]
        assert delegate_call["model"] == OPENAI_MODEL.split("/", 1)[1], delegate_call

        timeline = api.get(f"/conversations/{conversation_id}/timeline").json()
        delegate_starts = [
            event
            for row in timeline["messages"]
            for event in row.get("unifiedEvents", [])
            if event.get("type") == "start" and event.get("call_name") == name
        ]
        assert len(delegate_starts) == 2 and all(event["parent_call_id"] for event in delegate_starts)

        parts = api.get(f"/conversations/{conversation_id}/llm-format").json()["raw_parts"]
        assert [part["seq"] for part in parts] == sorted(part["seq"] for part in parts)
        requests = [part for part in parts if part["part_type"] == "sub_agent_request"]
        assert [part["tool_name"] for part in requests] == [name, name]
        for request, expected in zip(requests, ["DELEGATE_ROUND_ONE", f"STACK_E2E_REPLY {token}"], strict=True):
            scoped = [part for part in parts if part["parent_call_id"] == request["call_id"] and part["content"]]
            assert [part["part_type"] for part in scoped] == ["user", "agent_text"], scoped
            assert scoped[1]["content"] == expected
    finally:
        assert api.delete(f"/agents/{subagent_id}").status_code == 204


def root_end_call_id(events: list[dict]) -> str:
    [end] = [event for event in events if event["type"] == "end" and not event.get("parent_call_id")]
    return end["call_id"]
