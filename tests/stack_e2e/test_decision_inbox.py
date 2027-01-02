"""Two replicas, one tenant. Only the worker's HTTP server has the inbox and its login enabled."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import json
import os
import re
import secrets
import ssl
import time
from urllib.parse import parse_qs, urlsplit
import uuid

import httpx
import pytest

from tests.stack_e2e.control_helpers import chat_body, poll, script, scripted_subagent
from tests.stack_e2e.platform_helpers import _auth_service_token

pytestmark = [pytest.mark.stack, pytest.mark.live]

LOGIN = "https://example.net/login"
CALLBACK = "https://www.cursor.com/agents/mcp/oauth/callback"
INBOX = "/api/v1/decision-requests"
RESOURCE = "/mcp/inbox"
CONNECTIONS = "/api/v1/agent-mcp-connections"


def _human(subject: str) -> dict[str, str]:
    return _auth_service_token({"iss": LOGIN, "aud": "stack-api", "sub": subject, "tenant": os.environ["E2E_TENANT"]})


def test_inbox_is_unavailable_on_the_default_replica(api: httpx.Client, core_url: str) -> None:
    assert api.get("/decision-requests").status_code == 404
    assert api.post("/decision-requests", json={}).status_code == 404
    assert httpx.post(f"{core_url}{RESOURCE}").status_code == 404
    assert httpx.get(f"{core_url}/.well-known/oauth-protected-resource{RESOURCE}").status_code == 404


def test_unattended_question_survives_the_scheduled_turn_and_resumes_once(
    api: httpx.Client, provider: httpx.Client, worker_url: str
) -> None:
    """A signed service delegates the job. The person returns later and two tabs race to answer."""
    subject = uuid.uuid4().hex
    scheduler = _auth_service_token(
        {
            "sub": "scheduler",
            "tenant": os.environ["E2E_TENANT"],
            "token_use": "user_exchange",
            "actor_user_id": subject,
            "actor_provider": "stack",
            "actor_issuer": LOGIN,
            "scope": "agentflow:agent:chat",
        }
    )
    with (
        scripted_subagent(api, tools=["ask_question"]) as agent_id,
        httpx.Client(base_url=worker_url, headers=_human(subject), timeout=120) as person,
    ):
        question = {"id": "topic", "prompt": "What should the next report cover?"}
        marker = script(
            provider,
            {"tool": "ask_question", "arguments": {"questions": [question]}},
            {"text": "REPORT {tool_output} {user_text}"},
        )
        body = chat_body(marker, tools=None, stream=False, automated=True, origin_type="agent_chat", origin_id=subject)
        turn = api.post(f"/agents/{agent_id}/chat", headers=scheduler, json=body)
        assert turn.status_code == 200, turn.text
        conversation = f"/api/v1/conversations/{turn.json()['conversation_id']}"
        try:
            [first] = poll(
                lambda: person.get(f"{conversation}/runs").json()["runs"],
                lambda rows: rows and rows[0]["status"] not in {"queued", "running"},
                what="scheduled turn finishing without a listener",
            )
            assert first["status"] == "completed"
            page = person.get(INBOX)
            assert page.status_code == 200, page.text
            [decision] = page.json()["decisions"]
            assert decision["questions"][0]["prompt"] == question["prompt"]
            assert decision["kind"] == "agent_question"
            assert decision["conversation_id"] == turn.json()["conversation_id"]
            assert decision["status"] == "pending"

            def submit(text: str) -> httpx.Response:
                return person.post(f"{INBOX}/{decision['id']}/answer", json={"answers": {"topic": text}})

            topics = ["inventory", "delivery"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(submit, topics))
            assert sorted(r.status_code for r in responses) == [200, 409]
            [(winner, receipt)] = [
                (topic, r.json()) for topic, r in zip(topics, responses, strict=True) if r.status_code == 200
            ]
            assert receipt["answers"] == {"topic": winner}
            runs = poll(
                lambda: person.get(f"{conversation}/runs").json()["runs"],
                lambda rows: len(rows) >= 2 and all(row["status"] not in {"queued", "running"} for row in rows),
                what="resumed conversation",
            )
            assert [row["status"] for row in runs] == ["completed", "completed"]
            assert sum(row["message_id"].startswith("msg_question_answer_") for row in runs) == 1
            messages = person.get(f"{conversation}/timeline").json()["messages"]
            [answered] = [
                i for i, m in enumerate(messages) if m["type"] == "event" and m["content"] == "Question answered"
            ]
            [reply] = [m for m in messages[answered:] if m.get("role") == "assistant"]
            assert f"Answer: {winner}" in reply["content"]
            assert person.get(INBOX).json()["decisions"] == []
        finally:
            person.delete(conversation)


def _connect(browser: httpx.Client, subject: str, resource: str) -> tuple[dict, dict]:
    """A public client, a browser round trip to the fake identity provider and one code exchange."""
    loopback = "http://localhost:8787/callback"
    registered = browser.post(
        "/oauth/register",
        json={
            "client_name": "Cursor",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "redirect_uris": ["cursor://anysphere.cursor-mcp/oauth/callback", CALLBACK, loopback],
        },
    )
    assert registered.status_code == 201
    assert registered.json()["redirect_uris"] == [CALLBACK, loopback]
    client_id = registered.json()["client_id"]
    state, verifier = secrets.token_urlsafe(16), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    inbox = resource.endswith(RESOURCE)
    authorize = browser.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "scope": "agentflow:inbox offline_access" if inbox else "agentflow:read offline_access",
            "state": state,
            "resource": resource,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert authorize.status_code == 302
    location = authorize.headers["location"]
    assert location.partition("?")[0] == f"{LOGIN}/authorize"
    tls = ssl.create_default_context(cafile=os.environ["E2E_CA_BUNDLE"])
    with httpx.Client(proxy=os.environ["E2E_INTERNET_PROXY"], verify=tls) as login:
        redirect = login.get(location, headers={"X-Stack-User": subject})
    assert redirect.status_code == 302
    callback = redirect.headers["location"]
    assert callback.partition("?")[0] == str(browser.base_url.join("/oauth/callback/oidc"))
    consent = browser.get(callback)
    assert consent.status_code == 200
    if inbox:
        assert "see, create and answer your decisions" in consent.text
    [ticket] = re.findall(r'name="ticket" value="([^"]+)"', consent.text)
    approval = browser.post("/oauth/consent", data={"ticket": html.unescape(ticket), "decision": "approve"})
    assert approval.status_code == 303
    target = approval.headers["location"]
    assert target.partition("?")[0] == CALLBACK
    query = parse_qs(urlsplit(target).query)
    assert query["state"] == [state]
    exchange = {
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": query["code"][0],
        "code_verifier": verifier,
        "redirect_uri": CALLBACK,
        "resource": resource,
    }
    tokens = browser.post("/oauth/token", data=exchange)
    assert tokens.status_code == 200
    return tokens.json(), exchange


def _rpc(
    browser: httpx.Client, token: str, resource: str, method: str = "tools/list", **params: object
) -> httpx.Response:
    return browser.post(
        resource,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )


def _result(response: httpx.Response) -> dict:
    assert response.status_code == 200
    if response.headers["content-type"].startswith("text/event-stream"):
        [payload] = [line.removeprefix("data: ") for line in response.iter_lines() if line.startswith("data: ")]
        return json.loads(payload)["result"]
    return response.json()["result"]


def test_inbox_and_agent_tokens_cannot_cross_and_replaying_a_code_disconnects_its_grant(
    api: httpx.Client, worker_url: str
) -> None:
    subject = uuid.uuid4().hex
    with scripted_subagent(api, tools=[]) as agent_id, httpx.Client(base_url=worker_url, timeout=30) as browser:
        path = f"/api/v1/agents/{agent_id}/mcp-server"
        exposure = browser.put(path, json={"enabled": True, "enabled_tools": ["get_prompt"], "server_name": "stack"})
        assert exposure.status_code == 200
        resource = exposure.json()["url"]
        try:
            agent, _ = _connect(browser, subject, resource)
            inbox, exchange = _connect(browser, subject, f"{worker_url}{RESOURCE}")
            assert [tool["name"] for tool in _result(_rpc(browser, agent["access_token"], resource))["tools"]] == [
                "get_prompt"
            ]
            assert _rpc(browser, agent["access_token"], RESOURCE).status_code == 401
            assert _rpc(browser, inbox["access_token"], resource).status_code == 401
            assert _rpc(browser, inbox["access_token"], RESOURCE).status_code == 200
            replay = browser.post("/oauth/token", data=exchange)
            assert replay.status_code == 400
            assert replay.json()["error"] == "invalid_grant"
            assert _rpc(browser, inbox["access_token"], RESOURCE).status_code == 401
            assert _rpc(browser, agent["access_token"], resource).status_code == 200
        finally:
            browser.delete(path)


def test_card_and_rest_share_the_inbox_after_access_token_expiry(worker_url: str) -> None:
    """The client can read a human answer after refreshing, until the person disconnects it."""
    subject = uuid.uuid4().hex
    owner = _human(subject)
    stranger = _human(uuid.uuid4().hex)
    resource = f"{worker_url}{RESOURCE}"
    with httpx.Client(base_url=worker_url, timeout=30) as browser:
        metadata = f"/.well-known/oauth-protected-resource{RESOURCE}"
        challenge = browser.post(RESOURCE)
        assert challenge.status_code == 401
        assert f'resource_metadata="{worker_url}{metadata}"' in challenge.headers["WWW-Authenticate"]
        assert browser.get(metadata).json()["resource"] == resource
        tokens, exchange = _connect(browser, subject, resource)
        assert tokens["expires_in"] == int(os.environ["E2E_INBOX_EXPECTED_TTL"])
        expires_by = time.monotonic() + tokens["expires_in"]
        token = tokens["access_token"]
        initialized = _result(
            _rpc(
                browser,
                token,
                RESOURCE,
                "initialize",
                protocolVersion="2025-11-25",
                capabilities={},
                clientInfo={"name": "Cursor", "version": "1.0.0"},
            )
        )
        assert initialized["protocolVersion"] == "2025-11-25"
        tools = {tool["name"]: tool for tool in _result(_rpc(browser, token, RESOURCE))["tools"]}
        for name in ("answer_decision", "refresh_card"):
            assert tools[name]["_meta"]["ui"]["visibility"] == ["app"]
        uri = tools["list_decisions"]["_meta"]["ui"]["resourceUri"]
        [card] = _result(_rpc(browser, token, RESOURCE, "resources/read", uri=uri))["contents"]
        assert card["mimeType"] == "text/html;profile=mcp-app"
        assert card["uri"] == uri

        def call(name: str, arguments: dict, *, key: str | None = None) -> dict:
            meta = {"inbox": {"key": key}} if key is not None else {}
            return _result(_rpc(browser, token, RESOURCE, "tools/call", name=name, arguments=arguments, _meta=meta))

        payload = {
            "title": "Publish the report?",
            "options": [{"id": "now", "label": "Publish"}, {"id": "hold", "label": "Hold"}],
            "source": "Reports",
            "idempotency_key": uuid.uuid4().hex,
        }
        created = call("create_decision", payload)["structuredContent"]
        assert created["status"] == "pending"
        decision_id = created["id"]
        again = call("create_decision", payload)["structuredContent"]
        assert again["id"] == decision_id
        assert browser.get(INBOX, headers=stranger).json()["decisions"] == []
        assert browser.get(f"{INBOX}/{decision_id}", headers=stranger).status_code == 404
        assert browser.post(f"{INBOX}/{decision_id}/answer", json={}, headers=stranger).status_code == 404
        listed = call("list_decisions", {})
        [pending] = listed["structuredContent"]["decisions"]
        assert pending["id"] == decision_id
        keys = listed["_meta"]["inbox"]
        key = keys["answers"][decision_id]
        assert key not in json.dumps([listed["content"], listed["structuredContent"]])
        answer = {"id": decision_id, "answers": {"choice": "After the next review"}}
        refused = call("answer_decision", answer)
        assert refused["isError"] is True
        assert refused["structuredContent"]["code"] == "forbidden"
        result = call("answer_decision", answer, key=key)["structuredContent"]
        assert result["status"] == "answered"
        assert browser.get(f"{INBOX}/{decision_id}", headers=owner).json()["answers"] == answer["answers"]
        assert browser.post(f"{INBOX}/{decision_id}/answer", json={}, headers=owner).status_code == 409

        other = browser.post(INBOX, headers=owner, json={**payload, "idempotency_key": uuid.uuid4().hex})
        assert other.status_code == 201
        other_id = other.json()["id"]
        mismatched = call("answer_decision", {"id": other_id}, key=key)
        assert mismatched["isError"] is True
        assert mismatched["structuredContent"]["code"] == "forbidden"
        refreshed = call("refresh_card", {}, key=keys["refresh"])
        assert [d["id"] for d in refreshed["structuredContent"]["decisions"]] == [other_id]
        assert browser.post(f"{INBOX}/{other_id}/answer", headers=owner, json={}).status_code == 200
        refreshed = call("refresh_card", {}, key=refreshed["_meta"]["inbox"]["refresh"])
        assert refreshed["structuredContent"]["decisions"] == []

        # Observe a real expiry at the HTTP boundary before using the refresh grant.
        time.sleep(max(0, expires_by - time.monotonic()))
        assert _rpc(browser, token, RESOURCE).status_code == 401
        renewed = browser.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": exchange["client_id"],
                "refresh_token": tokens["refresh_token"],
                "resource": resource,
            },
        )
        assert renewed.status_code == 200
        token = renewed.json()["access_token"]
        assert call("get_decision", {"id": decision_id})["structuredContent"]["answers"] == answer["answers"]
        assert call("get_decision", {"id": other_id})["structuredContent"]["status"] == "skipped"
        [connection] = browser.get(CONNECTIONS, headers=owner).json()
        assert connection["resource_kind"] == "inbox"
        assert browser.delete(f"{CONNECTIONS}/{connection['id']}", headers=owner).status_code == 204
        assert _rpc(browser, token, RESOURCE).status_code == 401
