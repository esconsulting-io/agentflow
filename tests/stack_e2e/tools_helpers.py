"""Helpers for the tools and agent-config stack E2E tests.

Every mutation lands on a disposable sub-agent (``disposable_subagent``) or is
restored in ``finally``, because all stack tests share one tenant. Scripted
model turns use ``fake_llm_scripts.py``; MCP servers and their OAuth issuer
are served by ``fake_internet.py`` at its public origin (``public_origin``).
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import json
import os
import ssl
from typing import Any
import uuid

import httpx

from tests.stack_e2e.stack_client import MAIN_AGENT_ID, echo_token

OPENAI_MODEL = "openai/gpt-5.4"


def unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def script(provider: httpx.Client, *steps: dict[str, Any]) -> str:
    """Register scripted model steps; returns the ``STACK_E2E_SCRIPT <token>`` marker to send."""
    token = echo_token()
    response = provider.post("/__e2e/scripts", json={"token": token, "steps": list(steps)})
    assert response.status_code == 200, response.text
    return f"STACK_E2E_SCRIPT {token}"


def sse_events(text: str) -> list[dict]:
    return [json.loads(line.removeprefix("data: ")) for line in text.splitlines() if line.startswith("data: ")]


def chat_turn(
    api: httpx.Client,
    agent_id: str,
    message: str,
    *,
    conversation_id: str | None = None,
    stream: bool = True,
    **extra: Any,
) -> tuple[str, list[dict]]:
    """One chat turn with every assigned tool offered; returns (conversation id, events), errors included."""
    body = {
        "message": message,
        "message_id": f"up_{uuid.uuid4().hex}",
        "stream": stream,
        "conversation_id": conversation_id,
        **extra,
    }
    response = api.post(f"/agents/{agent_id}/chat", json=body)
    assert response.status_code == 200, response.text
    if not stream:
        payload = response.json()
        return payload["conversation_id"], payload["events"]
    events = sse_events(response.text)
    accepted = [event for event in events if event["type"] == "stream_accepted"]
    assert accepted, events[:5]
    return accepted[0]["content"]["conversation_id"], events


def root_end(events: list[dict]) -> dict:
    ends = [event for event in events if event["type"] == "end" and not event.get("parent_call_id")]
    assert len(ends) == 1, [event["type"] for event in events]
    return ends[0]


def subagent_body(name: str, **fields: Any) -> dict[str, Any]:
    """``POST /agents`` body for a MainAgent sub-agent on the scripted OpenAI model with nothing assigned."""
    return {
        "name": name,
        "description": "Disposable stack E2E sub-agent",
        "tool_ids": [],
        "knowledge_base_ids": [],
        "skill_ids": [],
        "artifact_type_ids": [],
        "guardrail_ids": [],
        "parent_ids": [MAIN_AGENT_ID],
        # gpt-5.4 accepts only its default temperature, so none is stored.
        "llm_config": {"model": OPENAI_MODEL, "max_tokens": 500},
        **fields,
    }


@contextlib.contextmanager
def disposable_subagent(api: httpx.Client, **fields: Any) -> Iterator[dict]:
    """A MainAgent sub-agent on the scripted OpenAI model, deleted afterwards."""
    response = api.post("/agents", json=subagent_body(unique("StackE2E"), **fields))
    assert response.status_code == 201, response.text
    agent = response.json()
    try:
        yield agent
    finally:
        deleted = api.delete(f"/agents/{agent['id']}")
        assert deleted.status_code in {204, 404}, deleted.text


def tool_id(api: httpx.Client, name: str) -> str:
    response = api.get("/tools")
    assert response.status_code == 200, response.text
    return next(tool["id"] for tool in response.json() if tool["name"] == name)


def public_origin() -> str:
    """``https://<public host>:<port>`` of the fake MCP and OAuth server.

    AgentFlow's MCP and OAuth clients ignore ``HTTPS_PROXY`` and connect only to a vetted public address, so the
    fake internet serves them on ``E2E_PUBLIC_SITE_HOST`` (see ``scripts/stack_e2e.sh``).
    """
    origin = os.environ.get("E2E_FAKE_PUBLIC_ORIGIN")
    assert origin, (
        "E2E_FAKE_PUBLIC_ORIGIN is unset: E2E_PUBLIC_SITE_HOST must name a globally routable address bound on this "
        "host (scripts/stack_e2e.sh aliases one onto loopback on Linux with passwordless sudo), because the MCP "
        "and OAuth clients' SSRF guard refuses loopback and private addresses and ignores proxies"
    )
    return origin


@contextlib.contextmanager
def internet() -> Iterator[httpx.Client]:
    """A "browser" that trusts the stack's test CA and reaches the fake public origin directly."""
    with httpx.Client(
        verify=ssl.create_default_context(cafile=os.environ["E2E_CA_BUNDLE"]),
        timeout=30,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        yield client
