"""HTTP contract tests against a disposable stack built from this checkout.

Every model call is answered by ``fake_llm_provider.py``: ``STACK_E2E_ECHO <t>``
comes back as ``STACK_E2E_REPLY <t>``. See ``conftest.py`` for how to run.
"""

from __future__ import annotations

import time
import uuid

import httpx
import pytest

from tests.stack_e2e.stack_client import MAIN_AGENT_ID, chat, echo_token, root_text
from tests.stack_e2e.tools_helpers import subagent_body

pytestmark = [pytest.mark.stack, pytest.mark.live]

ANTHROPIC_MODEL = "anthropic/claude-haiku-4-5-20251001"


def test_api_and_worker_are_live_and_ready(core_url: str, worker_url: str) -> None:
    """Fails if either process is down or the API would be pulled from the load balancer."""
    assert httpx.get(f"{core_url}/health").json() == {"status": "healthy"}
    ready = httpx.get(f"{core_url}/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["ready"] is True
    assert httpx.get(f"{worker_url}/health").json() == {"status": "healthy"}


def test_bearer_token_is_still_validated_with_dev_bypass(api: httpx.Client) -> None:
    """Fails if the local bypass also accepts an arbitrary bearer token."""
    response = api.get("/conversations", headers={"Authorization": "Bearer not-a-jwt"})
    # A non-JWT bearer is tried as a user token; this stack configures no verifier, so it fails closed.
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["code"] == "token_trust_missing", body
    assert body["message"] == body["detail"] == "User token verification is not configured.", body


def test_streamed_chat_round_trips_through_the_scripted_model(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a streamed MainAgent turn doesn't reach the model or its reply isn't streamed back."""
    token = echo_token()
    conversation_id, events = chat(api, MAIN_AGENT_ID, f"Please repeat STACK_E2E_ECHO {token}")
    conversations.append(conversation_id)

    deltas, result = root_text(events)
    assert f"STACK_E2E_REPLY {token}" in deltas
    assert f"STACK_E2E_REPLY {token}" in result
    # The agent turn itself (not only the title helper, a Chat Completions call) reached the scripted model,
    # whichever provider API the tenant's current MainAgent model speaks.
    seen = provider.get("/__e2e/requests").json()["requests"]
    turns = [entry for entry in seen if entry["answer"] == f"STACK_E2E_REPLY {token}"]
    assert any(entry["api"] in {"responses", "messages"} for entry in turns), turns


def test_conversation_history_persists_across_turns(api: httpx.Client, conversations: list[str]) -> None:
    """Fails if turns aren't stored in order, a follow-up opens a new conversation, or delete leaves it readable."""
    first, second = echo_token(), echo_token()
    conversation_id, _ = chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {first}")
    conversations.append(conversation_id)
    follow_up_id, _ = chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {second}", conversation_id=conversation_id)
    assert follow_up_id == conversation_id

    response = api.get(f"/conversations/{conversation_id}/messages")
    assert response.status_code == 200, response.text
    messages = [(message["role"], message["content"]) for message in response.json()["messages"]]
    assert [role for role, _ in messages] == ["user", "assistant", "user", "assistant"], messages
    assert first in messages[0][1] and f"STACK_E2E_REPLY {first}" in messages[1][1]
    assert second in messages[2][1] and f"STACK_E2E_REPLY {second}" in messages[3][1]

    listed = api.get("/conversations")
    assert listed.status_code == 200, listed.text
    assert conversation_id in [row["id"] for row in listed.json()["conversations"]]

    assert api.delete(f"/conversations/{conversation_id}").status_code == 204
    conversations.remove(conversation_id)
    assert api.get(f"/conversations/{conversation_id}").status_code == 404


def test_created_subagent_answers_through_anthropic(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a user-created sub-agent can't be created, chatted with (non-streamed) or deleted."""
    response = api.post(
        "/agents",
        json=subagent_body(
            f"StackE2E{uuid.uuid4().hex[:12]}",
            llm_config={"model": ANTHROPIC_MODEL, "temperature": 0, "max_tokens": 500},
        ),
    )
    assert response.status_code == 201, response.text
    agent_id = response.json()["id"]
    try:
        token = echo_token()
        conversation = api.post("/conversations", json={"agent_id": agent_id, "origin_type": "user_chat"})
        assert conversation.status_code == 200, conversation.text
        conversation_id = conversation.json()["conversation"]["id"]
        conversations.append(conversation_id)

        returned_id, events = chat(
            api, agent_id, f"STACK_E2E_ECHO {token}", stream=False, conversation_id=conversation_id
        )
        assert returned_id == conversation_id
        assert f"STACK_E2E_REPLY {token}" in root_text(events)[1]
        seen = provider.get("/__e2e/requests").json()["requests"]
        assert any(token in entry["text"] and entry["api"] == "messages" for entry in seen), seen
    finally:
        assert api.delete(f"/agents/{agent_id}").status_code == 204


def test_queued_batch_is_drained_by_the_worker_process(api: httpx.Client) -> None:
    """Fails if a queued batch is never picked up and finished by the WORKER_MODE=worker process.

    The web process runs no batch worker, so only the worker can move the job out of ``queued``.
    This asserts the job lifecycle, not the item answer: on main, inline completion items fail
    provider admission ("Redis admission requires a trusted funding context") because the batch
    worker binds no principal for them. Assert the item reply once that is fixed.
    """
    token = echo_token()
    response = api.post(
        "/batches",
        json={"items": [{"content": f"STACK_E2E_ECHO {token}"}], "system_prompt": "Repeat.", "model": ANTHROPIC_MODEL},
    )
    assert response.status_code in {200, 201, 202}, response.text
    batch = response.json()
    assert batch["status"] == "queued"

    deadline = time.monotonic() + 120
    while batch["status"] in {"queued", "processing"} and time.monotonic() < deadline:
        time.sleep(1)
        response = api.get(f"/batches/{batch['id']}")
        assert response.status_code == 200, response.text
        batch = response.json()
    assert batch["status"] == "completed", batch

    output = api.get(f"/batches/{batch['id']}/output", params={"format": "json"})
    assert output.status_code == 200, output.text
    [item] = output.json()["results"]
    assert item["input"]["content"] == f"STACK_E2E_ECHO {token}"
    assert item["status"] in {"completed", "failed"} and item["processed_at"], item
