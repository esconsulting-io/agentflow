"""Tools, toolkits, skills and MCP workflows against the disposable stack (Catalog area ``tools``).

Each test follows one ``WF:tools/*`` workflow over HTTP only. Scripted model
turns come from ``fake_llm_scripts.py``; the MCP servers and their OAuth
authorization server run in ``fake_internet.py`` at its public origin.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit
import uuid

import httpx
import pytest

from tests.stack_e2e.stack_client import MAIN_AGENT_ID, echo_token, root_text
from tests.stack_e2e.tools_helpers import (
    chat_turn,
    disposable_subagent,
    internet,
    public_origin,
    root_end,
    script,
    sse_events,
    tool_id,
    unique,
)

pytestmark = [pytest.mark.stack, pytest.mark.live]


def run_tool(api: httpx.Client, agent_id: str, tool: str, arguments: dict, **extra) -> httpx.Response:
    return api.post(f"/agents/{agent_id}/tools/{tool}/run", json={"arguments": arguments, "stream": False, **extra})


def tool_result(response: httpx.Response) -> object:
    """The tool's ``end`` result of a successful aggregated direct run."""
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert not [event for event in events if event["type"] == "error"], [event["content"] for event in events]
    [end] = [event for event in events if event["type"] == "end"]
    return end["content"]["result"]


def assigned(api: httpx.Client, agent_id: str, *, include_unavailable: bool = False) -> dict[str, dict]:
    response = api.get(f"/agents/{agent_id}/tools", params={"include_unavailable": include_unavailable})
    assert response.status_code == 200, response.text
    return {tool["name"]: tool for tool in response.json()}


# --------------------------------------------------------------------------- WF:tools/run-tool-directly
def test_run_tool_directly_streams_aggregates_and_rejects_disabled(api: httpx.Client) -> None:
    """Fails if a direct tool run doesn't return its events, loses its idempotency key, or a disabled tool runs."""
    calculator, ask = tool_id(api, "calculator"), tool_id(api, "ask_question")
    with disposable_subagent(api, tool_ids=[calculator, ask]) as agent:
        tools = assigned(api, agent["id"])
        assert tools["calculator"]["available"] is True

        arguments = {"number1": 2, "operator": "+", "number2": 3}
        assert tool_result(run_tool(api, agent["id"], "calculator", arguments)) == "Result: 5"

        streamed = api.post(
            f"/agents/{agent['id']}/tools/calculator/run",
            json={"arguments": {"number1": 6, "operator": "*", "number2": 7}, "stream": True},
        )
        assert streamed.status_code == 200, streamed.text
        assert streamed.headers["content-type"].startswith("text/event-stream")
        [end] = [event for event in sse_events(streamed.text) if event["type"] == "end"]
        assert end["content"]["result"] == "Result: 42"

        # A question's run streams it, takes the answer, and belongs to the idempotency key's conversation.
        key = unique("idem-")
        body = {
            "arguments": {"questions": [{"id": "q1", "prompt": "Continue?", "allow_freeform": True}]},
            "stream": True,
            "idempotency_key": key,
        }
        with api.stream("POST", f"/agents/{agent['id']}/tools/ask_question/run", json=body) as first:
            assert first.status_code == 200
            lines = first.iter_lines()
            question = next(
                event
                for event in (json.loads(line.removeprefix("data: ")) for line in lines if line.startswith("data: "))
                if event["type"] == "question_required"
            )
            answered = api.post(f"/questions/{question['content']['id']}/respond", json={"answers": {"q1": "yes"}})
            assert answered.status_code == 200, answered.text
            rest = [json.loads(line.removeprefix("data: ")) for line in lines if line.startswith("data: ")]
        [end] = [event for event in rest if event["type"] == "end"]
        assert end["content"]["success"] is True
        conversation_id = question["content"]["conversation_id"]
        conversation = api.get(f"/conversations/{conversation_id}")
        assert conversation.status_code == 200, conversation.text
        assert conversation.json()["origin_id"] == f"{agent['id']}:ask_question:{key}"
        runs = api.get(f"/conversations/{conversation_id}/runs")
        assert runs.status_code == 200, runs.text
        # An answer that lands after the turn ended starts the question's own follow-up run
        # (framework/agents/nonblocking_questions.py); only the idempotency key's run may come from the request.
        requested = [
            run["message_id"] for run in runs.json()["runs"] if not run["message_id"].startswith("msg_question_answer_")
        ]
        assert requested == [key]

        # Removing the assignment takes the tool away from the agent's direct runs.
        unassigned = api.delete(f"/agents/{agent['id']}/tools/{calculator}")
        assert unassigned.status_code == 204, unassigned.text
        assert "calculator" not in assigned(api, agent["id"], include_unavailable=True)
        rejected = run_tool(api, agent["id"], "calculator", arguments)
        assert rejected.status_code == 404, rejected.text


def test_direct_run_rejects_an_idempotent_retry_while_the_first_is_in_flight(api: httpx.Client) -> None:
    """Fails if a retry that arrives during the first run is executed or answered with anything but a 409."""
    origin = public_origin()
    created = api.post(
        "/mcp-servers",
        json={
            "name": unique("stacke2emcp"),
            "display_name": "Stack E2E held MCP",
            "endpoint_url": f"{origin}/mcp",
            "auth_type": "none",
        },
    )
    assert created.status_code == 201, created.text
    server_id = created.json()["id"]
    token, key = echo_token(), unique("idem-")
    try:
        discovered = api.post(f"/mcp-servers/{server_id}/test")
        assert discovered.status_code == 200, discovered.text
        [held] = [tool for tool in discovered.json()["tools"] if tool["remote_tool_name"] == "held_echo"]
        response = api.patch(f"/tools/{held['imported_tool_id']}", json={"approval_required": False})
        assert response.status_code == 200, response.text
        with disposable_subagent(api, tool_ids=[held["imported_tool_id"]]) as agent, internet() as browser:
            path = f"/agents/{agent['id']}/tools/{held['imported_tool_name']}/run"
            body = {"arguments": {"token": token}, "stream": True, "idempotency_key": key}
            try:
                with api.stream("POST", path, json=body) as first:
                    assert first.status_code == 200
                    events = (json.loads(line[6:]) for line in first.iter_lines() if line.startswith("data: "))
                    next(event for event in events if event["type"] == "start")
                    # The tool can't finish before its release, so the first run is in flight here.
                    duplicate = api.post(path, json={**body, "stream": False})
                    assert duplicate.status_code == 409, duplicate.text
                    assert duplicate.json()["detail"]["error_code"] == "duplicate_in_flight"
                    released = browser.post(f"{origin}/__e2e/release/{token}")
                    assert released.status_code == 204, released.text
                    [end] = [event for event in events if event["type"] == "end"]
            finally:
                browser.post(f"{origin}/__e2e/release/{token}")
            assert end["content"]["result"]["result"]["structuredContent"] == {"result": f"MCP_HELD {token}"}
            assert browser.get(f"{origin}/__e2e/state").json()["held_calls"].count(token) == 1
            [conversation_id] = {
                conversation["id"]
                for conversation in api.get("/conversations", params={"limit": 100}).json()["conversations"]
                if conversation["origin_id"] == f"{agent['id']}:{held['imported_tool_name']}:{key}"
            }
            runs = api.get(f"/conversations/{conversation_id}/runs")
            assert runs.status_code == 200, runs.text
            assert [run["message_id"] for run in runs.json()["runs"]] == [key], "the rejected retry must not run"
    finally:
        deleted = api.delete(f"/mcp-servers/{server_id}")
        assert deleted.status_code == 204, deleted.text


# --------------------------------------------------------------------------- WF:tools/run-subagent-directly
def test_run_subagent_directly_owns_and_continues_its_conversation(api: httpx.Client) -> None:
    """Fails if a direct sub-agent run isn't owned by it, can't continue, or accepts a foreign conversation."""
    with disposable_subagent(api) as agent, disposable_subagent(api) as other:
        first, second = echo_token(), echo_token()

        def run(agent_id: str, message: str, conversation_id: str | None = None) -> httpx.Response:
            return api.post(
                f"/agents/{MAIN_AGENT_ID}/sub-agents/{agent_id}/run",
                json={
                    "message": message,
                    "message_id": f"up_{uuid.uuid4().hex}",
                    "stream": False,
                    "conversation_id": conversation_id,
                },
            )

        response = run(agent["id"], f"STACK_E2E_ECHO {first}")
        assert response.status_code == 200, response.text
        conversation_id = response.json()["conversation_id"]
        assert f"STACK_E2E_REPLY {first}" in root_text(response.json()["events"])[1]
        try:
            conversation = api.get(f"/conversations/{conversation_id}")
            assert conversation.status_code == 200, conversation.text
            assert conversation.json()["agent_id"] == agent["id"]

            response = run(agent["id"], f"STACK_E2E_ECHO {second}", conversation_id)
            assert response.status_code == 200, response.text
            assert response.json()["conversation_id"] == conversation_id
            messages = api.get(f"/conversations/{conversation_id}/messages").json()["messages"]
            assert [message["role"] for message in messages] == ["user", "assistant", "user", "assistant"]
            assert f"STACK_E2E_REPLY {first}" in messages[1]["content"]
            assert f"STACK_E2E_REPLY {second}" in messages[3]["content"]

            foreign = run(other["id"], f"STACK_E2E_ECHO {echo_token()}", conversation_id)
            assert foreign.status_code in {403, 404, 409, 422}, foreign.text
            after = api.get(f"/conversations/{conversation_id}/messages").json()["messages"]
            assert len(after) == 4, "a rejected foreign run must not write to the conversation"
        finally:
            api.delete(f"/conversations/{conversation_id}")


# --------------------------------------------------------------------------- WF:tools/tool-catalog-and-assignment
CUSTOM_TOOL_SOURCE = """
export async function TOOL_NAME(value) {
  return { echoed: `CUSTOM_TOOL ${value}` };
}
"""


def test_tool_catalog_policies_and_assignments_reach_the_agent(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if workspace availability/approval changes don't persist, assignments don't show, or an unavailable
    tool is offered."""
    catalog = api.get("/tools")
    assert catalog.status_code == 200, catalog.text
    by_name = {tool["name"]: tool for tool in catalog.json()}
    calculator, transcript = by_name["calculator"], by_name["get_youtube_transcript"]
    # No seeded agent is assigned the calculator on main, but load_skill is; the catalog names each tool's agents.
    assert by_name["load_skill"]["agents"], "the catalog lists which agents use each tool"

    with disposable_subagent(api) as agent:
        # Assign existing catalog tools and create a custom sandbox tool assigned to the agent.
        for tool in (calculator, transcript):
            response = api.put(f"/agents/{agent['id']}/tools/{tool['id']}", json={})
            assert response.status_code in {200, 201}, response.text
        custom_name = unique("stack_e2e_custom_")
        response = api.post(
            "/tools",
            json={
                "name": custom_name,
                "description": "Echo a value from the sandbox.",
                "function_code": CUSTOM_TOOL_SOURCE.replace("TOOL_NAME", custom_name),
                "parameters": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
                "agent_ids": [agent["id"]],
            },
        )
        assert response.status_code in {200, 201}, response.text
        custom_id = response.json()["id"]
        restore: list[tuple[str, dict]] = []
        try:
            response = api.patch(f"/tools/{transcript['id']}", json={"available": False})
            assert response.status_code == 200, response.text
            restore.append((transcript["id"], {"available": True}))
            response = api.patch(f"/tools/{calculator['id']}", json={"approval_required": True})
            assert response.status_code == 200, response.text
            restore.append((calculator["id"], {"approval_required": calculator["approval_required"]}))

            tools = assigned(api, agent["id"], include_unavailable=True)
            assert tools["calculator"]["approval_required"] is True
            assert tools["get_youtube_transcript"]["available"] is False
            assert "get_youtube_transcript" not in assigned(api, agent["id"])
            assert tools[custom_name]["available"] is True
            listed = api.get("/tools", params={"include_unavailable": True}).json()
            catalog = {tool["name"]: tool for tool in listed}
            assert catalog["get_youtube_transcript"]["available"] is False
            assert "get_youtube_transcript" not in {tool["name"] for tool in api.get("/tools").json()}
            assert catalog["calculator"]["approval_required"] is True
            assert any(agent["name"] in json.dumps(entry) for entry in catalog["calculator"]["agents"])

            assert tool_result(run_tool(api, agent["id"], custom_name, {"value": "abc"})) == {
                "echoed": "CUSTOM_TOOL abc"
            }

            # The model is not offered the unavailable tool: a scripted call to it is refused by the fake model.
            marker = script(provider, {"tool": "get_youtube_transcript", "arguments": {"video_id": "x"}})
            conversation_id, events = chat_turn(api, agent["id"], f"Get it. {marker}")
            try:
                result = root_end(events)["content"]["result"]
                assert "STACK_E2E_SCRIPT_ERROR tools not offered: ['get_youtube_transcript']" in result
            finally:
                api.delete(f"/conversations/{conversation_id}")
        finally:
            for tool, body in restore:
                assert api.patch(f"/tools/{tool}", json=body).status_code == 200
            api.delete(f"/tools/{custom_id}")


# --------------------------------------------------------------------------- WF:tools/customer-toolkit
def _toolkit_source(tool_name: str) -> str:
    return f"""
/**
 * @tool
 * @name {tool_name}
 * @description Stack E2E toolkit tool.
 */
export async function {tool_name}(value) {{
  return {{ value: `TOOLKIT ${{value}}` }};
}}
"""


def test_customer_toolkit_imports_runs_in_sandbox_and_uninstalls(api: httpx.Client) -> None:
    """Fails if toolkit import isn't atomic, its tool doesn't run in SugarBun, or uninstall leaves it active."""
    module = unique("stack-e2e-kit-")
    tool_name = unique("stack_e2e_kit_")
    source = _toolkit_source(tool_name)
    with disposable_subagent(api) as agent:
        validated = api.post("/toolkits/validate", json={"source": source, "module_name": module})
        assert validated.status_code == 200, validated.text
        assert [tool["name"] for tool in validated.json()["tools"]] == [tool_name]
        invalid = api.post("/toolkits/validate", json={"source": "export async function (", "module_name": module})
        assert invalid.status_code in {200, 422}, invalid.text
        if invalid.status_code == 200:
            assert invalid.json()["errors"], invalid.json()

        broken_module = unique("stack-e2e-broken-")
        broken = api.post(
            "/toolkits/import",
            json={
                "source": _toolkit_source(unique("stack_e2e_broken_")) + "\nexport async function (",
                "module_name": broken_module,
                "agent_id": agent["id"],
            },
        )
        assert broken.status_code == 422, broken.text
        listed = api.get("/toolkits")
        assert listed.status_code == 200, listed.text
        assert broken_module not in json.dumps(listed.json()), "a failed import must leave no rows"

        imported = api.post("/toolkits/import", json={"source": source, "module_name": module, "agent_id": agent["id"]})
        assert imported.status_code == 200, imported.text
        try:
            assert tool_name in assigned(api, agent["id"])
            assert tool_result(run_tool(api, agent["id"], tool_name, {"value": "abc"})) == {"value": "TOOLKIT abc"}
            assert module in json.dumps(api.get("/toolkits").json())
        finally:
            uninstalled = api.delete(f"/toolkits/{module}")
            assert uninstalled.status_code == 200, uninstalled.text
        assert tool_name not in assigned(api, agent["id"])
        assert run_tool(api, agent["id"], tool_name, {"value": "abc"}).status_code == 404
        catalog = {tool["name"]: tool for tool in api.get("/tools", params={"include_unavailable": True}).json()}
        assert tool_name not in catalog or catalog[tool_name]["available"] is False


# --------------------------------------------------------------------------- WF:tools/skills
SKILL_MD = """---
name: {name}
description: Stack E2E skill that explains the calculator.
required_tools:
  - calculator
tags:
  - stack-e2e
---
# Calculator help

Use the calculator for arithmetic.
"""


def test_skill_import_create_update_and_assign(api: httpx.Client) -> None:
    """Fails if a skill can't be previewed, created with files, updated, assigned and read back."""
    name = unique("stack-e2e-skill-")
    files = {"SKILL.md": SKILL_MD.format(name=name), "reference/notes.md": "STACK_E2E_SKILL_FILE"}
    preview = api.post("/skills/preview", json={"files": files})
    assert preview.status_code == 200, preview.text
    draft = preview.json()
    assert draft["name"] == name and draft["required_tools"] == ["calculator"]
    assert draft["files"] == {"reference/notes.md": "STACK_E2E_SKILL_FILE"}

    created = api.post("/skills", json=draft)
    assert created.status_code in {200, 201}, created.text
    skill_id = created.json()["id"]
    try:
        updated = api.patch(f"/skills/{skill_id}", json={"required_tools": ["calculator", "get_current_time"]})
        assert updated.status_code == 200, updated.text
        detail = api.get(f"/skills/{skill_id}")
        assert detail.status_code == 200, detail.text
        assert sorted(detail.json()["required_tools"]) == ["calculator", "get_current_time"]
        assert "Use the calculator for arithmetic." in detail.json()["body"]
        note = api.get(f"/skills/{skill_id}/files/reference/notes.md")
        assert note.status_code == 200 and "STACK_E2E_SKILL_FILE" in note.text, note.text

        with disposable_subagent(api) as agent:
            attached = api.put(f"/agents/{agent['id']}/skills/{skill_id}")
            assert attached.status_code == 200, attached.text
            skills = api.get(f"/agents/{agent['id']}/skills")
            assert skills.status_code == 200, skills.text
            assert name in json.dumps(skills.json())
            # Required tools converge onto the agent with the skill.
            tools = assigned(api, agent["id"])
            assert {"load_skill", "calculator", "get_current_time"} <= set(tools)
    finally:
        assert api.delete(f"/skills/{skill_id}").status_code == 204


# --------------------------------------------------------------------------- WF:tools/mcp-server
def test_mcp_server_tools_and_resources_are_used_by_an_agent(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if an MCP server can't be added, tested and imported, or its tools/resources don't reach chat."""
    name = unique("stacke2emcp")
    origin = public_origin()
    created = api.post(
        "/mcp-servers",
        json={
            "name": name,
            "display_name": "Stack E2E MCP",
            "endpoint_url": f"{origin}/mcp",
            "auth_type": "none",
        },
    )
    assert created.status_code == 201, created.text
    server_id = created.json()["id"]
    try:
        # Testing the connection refreshes the catalog and imports the tools that are new.
        discovered = api.post(f"/mcp-servers/{server_id}/test")
        assert discovered.status_code == 200, discovered.text
        remote = {tool["remote_tool_name"]: tool for tool in discovered.json()["tools"]}
        assert set(remote) == {"echo_token", "held_echo"}
        assert all(tool["imported_tool_id"] for tool in remote.values()), remote
        echo_name = remote["echo_token"]["imported_tool_name"]
        held = remote["held_echo"]

        # A workspace choice (held_echo unavailable) survives a re-test; importing again is refused, not duplicated.
        response = api.patch(f"/tools/{held['imported_tool_id']}", json={"available": False})
        assert response.status_code == 200, response.text
        rediscovered = {
            tool["remote_tool_name"]: tool for tool in api.post(f"/mcp-servers/{server_id}/test").json()["tools"]
        }
        assert rediscovered["held_echo"]["imported_available"] is False
        assert rediscovered["echo_token"]["imported_tool_id"] == remote["echo_token"]["imported_tool_id"]
        again = api.post(f"/mcp-servers/{server_id}/import-tools", json={"remote_tool_name": "echo_token"})
        assert again.status_code != 201, again.text  # the exact 409 contract is test_mcp_reimport_is_a_conflict
        imported = [tool for tool in api.get("/tools").json() if tool["id"] == remote["echo_token"]["imported_tool_id"]]
        assert len(imported) == 1 and echo_name in {tool["name"] for tool in api.get("/tools").json()}

        response = api.patch(f"/tools/{remote['echo_token']['imported_tool_id']}", json={"approval_required": False})
        assert response.status_code == 200, response.text
        resource_tools = [tool_id(api, "list_mcp_resources"), tool_id(api, "read_mcp_resource")]
        with disposable_subagent(api, tool_ids=[remote["echo_token"]["imported_tool_id"], *resource_tools]) as agent:
            token = echo_token()
            # main wraps the MCP CallToolResult in an envelope that marks it as untrusted external content.
            result = tool_result(run_tool(api, agent["id"], echo_name, {"token": token}))
            assert result["type"] == "mcp_tool_result" and result["content_trust"] == "untrusted_external"
            assert result["result"]["structuredContent"] == {"result": f"MCP_ECHO {token}"}
            assert result["result"]["isError"] is False

            marker = script(
                provider,
                {"tool": "list_mcp_resources", "arguments": {"server": name}},
                {"tool": "read_mcp_resource", "arguments": {"server": name, "uri": "stackdocs://notes/readme"}},
                {"tool": echo_name, "arguments": {"token": token}},
                {"text": "STACK_E2E_DONE {tool_output}"},
            )
            conversation_id, events = chat_turn(api, agent["id"], f"Use the MCP server. {marker}")
            try:
                assert not [event for event in events if event["type"] == "error"], events
                assert f"MCP_ECHO {token}" in root_end(events)["content"]["result"]
                timeline = json.dumps(api.get(f"/conversations/{conversation_id}/timeline").json())
                assert "stackdocs://notes/readme" in timeline
                assert "STACK_E2E_MCP_RESOURCE readme" in timeline
            finally:
                api.delete(f"/conversations/{conversation_id}")
    finally:
        deleted = api.delete(f"/mcp-servers/{server_id}")
        assert deleted.status_code == 204, deleted.text


def test_mcp_reimport_is_a_conflict(api: httpx.Client) -> None:
    """Fails if importing an already imported MCP tool isn't refused as a 409 conflict."""
    created = api.post(
        "/mcp-servers",
        json={
            "name": unique("stacke2emcp"),
            "display_name": "Stack E2E MCP re-import",
            "endpoint_url": f"{public_origin()}/mcp",
            "auth_type": "none",
        },
    )
    assert created.status_code == 201, created.text
    server_id = created.json()["id"]
    try:
        discovered = api.post(f"/mcp-servers/{server_id}/test")
        assert discovered.status_code == 200, discovered.text
        again = api.post(f"/mcp-servers/{server_id}/import-tools", json={"remote_tool_name": "echo_token"})
        assert again.status_code == 409, again.text
        assert again.json()["code"] == "mcp_tool_already_imported", again.text
    finally:
        deleted = api.delete(f"/mcp-servers/{server_id}")
        assert deleted.status_code == 204, deleted.text


# An origin in the stack's MCP_OAUTH_COMPLETION_ORIGINS (scripts/stack_e2e.sh).
COMPLETION_URL = "http://localhost:3000/mcp/oauth/complete"


def _authorize(start_url: str) -> str:
    """Follow the provider's consent redirect like a browser; returns the redirect target."""
    with internet() as browser:
        response = browser.get(start_url)
    assert response.status_code == 302, response.text
    return response.headers["location"]


def test_mcp_oauth_flow_callback_connects_the_user_and_reauth_on_resource_change(api: httpx.Client) -> None:
    """Fails if the OAuth flow, AgentFlow's callback handoff and completion don't connect the user, a replayed
    completion succeeds, or a resource change keeps the old grant."""
    origin = public_origin()
    created = api.post(
        "/mcp-servers",
        json={
            "name": unique("stacke2eoauth"),
            "display_name": "Stack E2E OAuth MCP",
            "endpoint_url": f"{origin}/oauth-mcp",
            "auth_type": "oauth",
            "oauth_issuer": origin,
            "oauth_client_id": "stack-e2e-client",
            "oauth_client_secret": uuid.uuid4().hex,
            "oauth_scopes": "notes.read",
        },
    )
    assert created.status_code == 201, created.text
    server = created.json()
    server_id = server["id"]
    try:
        # auth_type "oauth" fixes the credential owner to each user (main dropped default_credential_scope).
        assert server["auth_type"] == "oauth" and server["has_oauth_client_secret"] is True
        assert server["credentials"] == []
        # Without the user's grant the protected server can't be reached.
        assert api.post(f"/mcp-servers/{server_id}/test").status_code >= 400

        flow = api.post(f"/mcp-servers/{server_id}/oauth-flows", json={"completion_url": COMPLETION_URL})
        assert flow.status_code == 201, flow.text
        flow_id = flow.json()["flow_id"]
        authorization = urlsplit(flow.json()["authorization_url"])
        query = parse_qs(authorization.query)
        assert f"{authorization.scheme}://{authorization.netloc}{authorization.path}" == f"{origin}/authorize"
        assert query["client_id"] == ["stack-e2e-client"] and query["code_challenge_method"] == ["S256"]
        assert api.get(f"/mcp-servers/{server_id}/oauth-flows/{flow_id}").json() == {"status": "pending"}

        # The provider redirects the browser to AgentFlow's own callback. On main the unauthenticated callback only
        # hands the code to the app's completion page; the signed-in user who started the flow completes it.
        callback = _authorize(flow.json()["authorization_url"])
        code = parse_qs(urlsplit(callback).query)["code"][0]
        landing = httpx.get(callback, timeout=30)
        assert landing.status_code == 200, landing.text
        assert "Finishing connection" in landing.text and flow_id in landing.text
        assert api.get(f"/mcp-servers/{server_id}/oauth-flows/{flow_id}").json() == {"status": "pending"}
        complete_path = f"/mcp-servers/{server_id}/oauth-flows/{flow_id}/complete"
        completed = api.post(complete_path, json={"code": code})
        assert completed.status_code == 200, completed.text
        assert completed.json() == {"status": "completed"}
        assert api.get(f"/mcp-servers/{server_id}/oauth-flows/{flow_id}").json() == {"status": "completed"}
        replayed = api.post(complete_path, json={"code": code})
        assert replayed.status_code == 409, replayed.text

        # The user credential now authorizes discovery against the protected server.
        discovered = api.post(f"/mcp-servers/{server_id}/test")
        assert discovered.status_code == 200, discovered.text
        assert {tool["remote_tool_name"] for tool in discovered.json()["tools"]} == {"echo_token", "held_echo"}

        with internet() as browser:
            issued = browser.get(f"{origin}/__e2e/state").json()
        assert [entry["event"] for entry in issued["log"]].count("token") >= 1
        assert any(uses > 0 for uses in issued["token_uses"]), "the MCP server must have seen an issued token"
        [own] = api.get(f"/mcp-servers/{server_id}/credentials/self").json()
        assert own["status"] == "active" and own["needs_reauth"] is False

        # Changing the protected resource the grant was issued for forces the connected user to reconnect.
        changed = api.patch(f"/mcp-servers/{server_id}", json={"oauth_resource": f"{origin}/oauth-mcp-v2"})
        assert changed.status_code == 200, changed.text
        [own] = api.get(f"/mcp-servers/{server_id}/credentials/self").json()
        assert own["needs_reauth"] is True, own
    finally:
        deleted = api.delete(f"/mcp-servers/{server_id}")
        assert deleted.status_code == 204, deleted.text
