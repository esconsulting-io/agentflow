"""Live MainAgent journeys for the knowledge-base and attachment tools, including a conversation stored before
``read_file`` was retired and ``list_directory`` / ``list_knowledge_bases`` were deleted.

Requires a running AgentFlow API with a real LLM and embeddings at ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``), authenticating with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set and otherwise through
``DEV_AUTH_BYPASS=true`` as a tenant admin. The suite creates its own uploads and knowledge base through the API. The
pre-split conversation is written straight into the server's tenant database, named by ``AGENTFLOW_E2E_TENANT`` on
the server ``DATABASE_URL`` points at. Assertions are structural: which tools ran, their arguments, terminal success,
and a fact only the expected read could supply.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import json
import os
from typing import Any
import uuid

import httpx
import pytest
import pytest_asyncio

from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.utils.datetime_utils import utc_now_naive

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live, pytest.mark.asyncio(loop_scope="module")]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 300.0
_CALL_TYPES = {"tool", "sub_tool"}
_RETIRED = {"read_file"}
_DELETED = {"list_directory", "list_knowledge_bases"}
_OWNED_CONVERSATIONS: set[str] = set()
_OWNED_UPLOADS: set[str] = set()

_VENDORS = (
    "vendor,category,spend_usd\n"
    "BlueGate Logistics,freight,92000\n"
    "Acme Sensors,instrumentation,184000\n"
    "Coriolis Labs,testing,41000\n"
    "Delta Fasteners,hardware,23500\n"
)
_TRACE_LINES = [
    f"t={index:05d} sensor=HX-{index % 17:02d} reading={(index * 37) % 1000:04d} ok" for index in range(700)
]
_TRACE_LINES.append("FINAL t=00700 sensor=HX-09 reading=7741 checksum=ok")
_TRACE = "\n".join(_TRACE_LINES) + "\n"
_STORED_PAGE_CHARS = 12_000
# A procedure long enough (~45k characters, far more chunks than one search returns) that only reading the whole
# document yields every step; the completion code lives in the last step.
_RESTART_STEPS = [
    *(
        f"Check valve bank {index} on the Kestrel manifold, confirm its seal is green, note tag K-{index:03d}."
        for index in range(1, 120)
    ),
    "Log the restart in the maintenance ledger with the code KESTREL-RESTART-OK-5591.",
]


@dataclass
class Call:
    name: str
    arguments: dict[str, Any]
    result: Any = None
    succeeded: bool = False
    error_type: str | None = None


@dataclass
class ChatTurn:
    conversation_id: str = ""
    answer: str = ""
    root_succeeded: bool = False
    calls: list[Call] = field(default_factory=list)

    def named(self, name: str) -> list[Call]:
        return [call for call in self.calls if call.name == name]


def _headers(content_type: str | None = "application/json") -> dict[str, str]:
    headers = {"Content-Type": content_type} if content_type else {}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


def _json_object(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError:
        return value


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0))


@pytest_asyncio.fixture(scope="module", loop_scope="module", autouse=True)
async def _cleanup_created_resources() -> AsyncIterator[None]:
    """Track IDs at creation so failed assertions also leave no test-owned uploads or conversations."""
    try:
        yield
    finally:
        failures = []
        async with _client() as client:
            # Delete standalone uploads before conversations, whose deletion cascades their attachments.
            for path in [
                *(f"attachments/{file_id}" for file_id in _OWNED_UPLOADS),
                *(f"conversations/{conversation_id}" for conversation_id in _OWNED_CONVERSATIONS),
            ]:
                response = await client.delete(f"{_BASE_URL}/api/v1/{path}", headers=_headers())
                if response.status_code != 200:
                    failures.append((path, response.status_code, response.text[:500]))
        _OWNED_UPLOADS.clear()
        _OWNED_CONVERSATIONS.clear()
        assert not failures, failures


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    [agent] = [agent for agent in agents if agent.get("name") == "MainAgent"]
    return str(agent["id"])


async def _chat(message: str, *, conversation_id: str | None = None) -> ChatTurn:
    """Stream one MainAgent turn, then read this turn's tool calls from the persisted conversation timeline."""
    turn = ChatTurn()
    async with _client() as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"kb/files E2E requires a running AgentFlow API at {_BASE_URL}")
        message_id = f"e2e_msg_{uuid.uuid4().hex[:12]}"
        body: dict[str, Any] = {"message": message, "message_id": message_id, "stream": True}
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        root_call_id: str | None = None
        async with client.stream(
            "POST", f"{_BASE_URL}/api/v1/agents/{agent_id}/chat", json=body, headers=_headers()
        ) as response:
            assert response.status_code == 200, (await response.aread()).decode()[:500]
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                content = event.get("content")
                if event.get("type") == "stream_accepted":
                    turn.conversation_id = content["conversation_id"]
                    if conversation_id is None:
                        _OWNED_CONVERSATIONS.add(turn.conversation_id)
                elif event.get("type") == "start" and event.get("parent_call_id") is None:
                    root_call_id = event.get("call_id")
                elif (
                    event.get("type") == "end"
                    and event.get("parent_call_id") is None
                    and isinstance(content, dict)
                    and isinstance(content.get("result"), str)
                ):
                    turn.answer = content["result"]
                    turn.root_succeeded = True
        assert turn.root_succeeded, "MainAgent turn did not reach a successful root END event"
        timeline = await client.get(
            f"{_BASE_URL}/api/v1/conversations/{turn.conversation_id}/timeline", headers=_headers()
        )
        assert timeline.status_code == 200, timeline.text[:500]

    calls_by_id: dict[str, Call] = {}
    for timeline_message in timeline.json()["messages"]:
        for event in timeline_message.get("unifiedEvents", []):
            call_id = event["call_id"]
            if event.get("parent_call_id") is None:
                continue
            if root_call_id is not None and event.get("root_call_id") not in (None, root_call_id):
                continue
            if event["type"] == "start" and event.get("call_type") in _CALL_TYPES:
                call = Call(name=event["call_name"], arguments=_json_object(event["content"].get("input")) or {})
                calls_by_id[call_id] = call
                turn.calls.append(call)
            elif event["type"] == "end" and call_id in calls_by_id:
                calls_by_id[call_id].result = _json_object(event["content"])
                calls_by_id[call_id].succeeded = True
            elif event["type"] == "error" and call_id in calls_by_id:
                content = event.get("content") or {}
                calls_by_id[call_id].error_type = content.get("error_type") if isinstance(content, dict) else None
    return turn


async def _upload(name: str, text: str, *, conversation_id: str | None = None) -> str:
    async with _client() as client:
        response = await client.post(
            f"{_BASE_URL}/api/v1/attachments",
            files={"file": (name, text.encode(), "text/plain")},
            data={"conversation_id": conversation_id} if conversation_id else {},
            headers=_headers(None),
        )
    assert response.status_code == 200, response.text[:500]
    file_id = response.json()["file_id"]
    if conversation_id is None:
        _OWNED_UPLOADS.add(file_id)
    return file_id


def _assert_no_retired_tool_ran(turn: ChatTurn) -> None:
    assert [call.name for call in turn.calls if call.name in _RETIRED | _DELETED and call.succeeded] == []


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def kestrel_kb() -> AsyncIterator[str]:
    """A KB holding a long runbook whose restart procedure spans more chunks than one search returns."""
    filler = "".join(
        f"## Appendix {index}\n\nRoutine inspection note {index}: belts, guards and labels were checked.\n\n"
        for index in range(60)
    )
    procedure = "## Kestrel restart procedure\n\n" + "".join(
        f"{number}. {step}\n\nOperator note for step {number}: record the time, your initials, and the gauge "
        "pressure before moving on; if the gauge drifts, stop and page the shift lead.\n\n"
        for number, step in enumerate(_RESTART_STEPS, 1)
    )
    runbook = f"# Kestrel Operations Runbook\n\n{filler}{procedure}{filler}"
    async with _client() as client:
        response = await client.post(
            f"{_BASE_URL}/api/v1/knowledge-bases",
            files=[("files", ("kestrel_runbook.md", runbook.encode(), "text/markdown"))],
            data={
                "name": f"Kestrel Runbook {uuid.uuid4().hex[:6]}",
                "description": "Kestrel plant operations runbook, including the restart procedure",
                "chunk_size": "300",
                "enable_llm_enrichment": "false",
                "chunk_context_model": "",
            },
            headers=_headers(None),
        )
        assert response.status_code == 201, response.text[:800]
        kb_id = response.json()["id"]
    try:
        async with _client() as client:
            agent_id = await _main_agent_id(client)
            attached = await client.post(
                f"{_BASE_URL}/api/v1/agents/{agent_id}/knowledge-bases/{kb_id}", headers=_headers()
            )
            assert attached.status_code == 200, attached.text[:500]
        yield kb_id
    finally:
        async with _client() as client:
            # KB deletion also removes its agent assignments, including a partially completed attach.
            deleted = await client.delete(f"{_BASE_URL}/api/v1/knowledge-bases/{kb_id}", headers=_headers())
            assert deleted.status_code == 200, deleted.text[:500]


async def test_main_agent_finds_an_earlier_upload_by_name_and_reads_it() -> None:
    """Fails when MainAgent cannot locate an earlier upload with search_attachments and read it with
    read_attachment, invents an id, routes the question to KB search, or reaches for a retired tool."""
    file_id = await _upload("vendor_spend_2026.csv", _VENDORS)

    turn = await _chat("What was the largest vendor line in the vendor spend CSV I uploaded earlier?")

    assert any(call.succeeded for call in turn.named("search_attachments"))
    reads = [call for call in turn.named("read_attachment") if call.succeeded]
    assert reads
    assert {call.arguments["file_id"] for call in reads} == {file_id}
    assert turn.named("retrieval") == []
    _assert_no_retired_tool_ran(turn)
    assert "Acme Sensors" in turn.answer


async def test_main_agent_reads_a_whole_kb_document_after_retrieval(kestrel_kb: str) -> None:
    """Fails when MainAgent does not follow a retrieval passage into read_kb_document for a full procedure, calls
    the deleted KB catalog tool, or misses a step that lives outside the retrieved passages."""
    turn = await _chat(
        "List every numbered step of the Kestrel restart procedure exactly as written in the runbook, "
        "from step 1 through the final step."
    )

    searches = [call for call in turn.named("retrieval") if call.succeeded]
    assert searches
    reads = [call for call in turn.named("read_kb_document") if call.succeeded]
    assert reads
    assert all(call.arguments["source"].startswith(f"kb://{kestrel_kb}/") for call in reads)
    assert turn.named("list_knowledge_bases") == []
    _assert_no_retired_tool_ran(turn)
    assert "KESTREL-RESTART-OK-5591" in turn.answer


async def _store_pre_split_conversation(file_id: str) -> str:
    """Write a conversation exactly as the pre-split runtime persisted it: read_file with a continuation cursor,
    list_directory and list_knowledge_bases calls and their results."""
    async with _client() as client:
        response = await client.post(
            f"{_BASE_URL}/api/v1/conversations", json={"title": "Sensor trace review"}, headers=_headers()
        )
    assert response.status_code == 200, response.text[:500]
    conversation_id = response.json()["conversation"]["id"]
    _OWNED_CONVERSATIONS.add(conversation_id)
    cursor = (
        base64.urlsafe_b64encode(
            json.dumps({"file_id": file_id, "offset": _STORED_PAGE_CHARS}, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    stored_page = "\n".join(
        [
            "**Uploaded File:** sensor_trace.txt (.txt)",
            f"**UUID:** {file_id}",
            f"**Size:** {len(_TRACE.encode()):,} bytes",
            "**Uploaded:** 2026-09-29 14:02:11",
            f"**Summary:** Text file with {len(_TRACE.split())} words",
            "",
            "**Content:**",
            _TRACE[:_STORED_PAGE_CHARS],
            f"... [more content available: call read_file with cursor={cursor}] ...",
        ]
    )
    root = "root_pre_split"
    now = utc_now_naive()
    parts = [
        ("user", None, None, None, "Read the sensor trace I attached and tell me what it covers."),
        ("tool_request", "call_read_file", "read_file", {"path": file_id}, None),
        ("tool_response", "call_read_file", "read_file", {"result": stored_page, "type": "string"}, None),
        ("tool_request", "call_list_directory", "list_directory", {"directory": "."}, None),
        (
            "tool_response",
            "call_list_directory",
            "list_directory",
            {"result": "No files found matching ./*", "type": "string"},
            None,
        ),
        ("tool_request", "call_list_kbs", "list_knowledge_bases", {}, None),
        ("tool_response", "call_list_kbs", "list_knowledge_bases", {"knowledge_bases": [], "total_count": 0}, None),
        (
            "agent_text",
            None,
            None,
            None,
            "I read the first 12,000 characters of sensor_trace.txt: HX sensor readings, one per line. "
            "More of the file remains; I can continue from where I stopped.",
        ),
    ]
    async with tenant_context(os.environ["AGENTFLOW_E2E_TENANT"]):
        db = await get_database()
        for seq, (part_type, call_id, tool_name, payload, content) in enumerate(parts, 1):
            is_request = part_type == "tool_request"
            is_response = part_type == "tool_response"
            await ConversationPartStore(db).create_conversation_part(
                ConversationPartData(
                    id=f"pre_split_{uuid.uuid4().hex[:12]}",
                    conversation_id=conversation_id,
                    part_type=part_type,
                    seq=seq,
                    content=content,
                    call_id=call_id if call_id else (root if part_type == "agent_text" else None),
                    parent_call_id=root if call_id else None,
                    root_call_id=root if call_id or part_type == "agent_text" else None,
                    tool_name=tool_name,
                    input_data=payload if is_request else None,
                    output_data=payload if is_response else None,
                    status="completed" if is_response else ("running" if is_request else None),
                    started_at=now,
                    completed_at=now if is_response else None,
                )
            )
    return conversation_id


async def test_a_conversation_stored_before_the_split_resumes_on_read_attachment() -> None:
    """Fails when a conversation holding stored read_file / list_directory / list_knowledge_bases calls can no longer
    continue or render: the provider rejects the replayed history, the stored calls of the deleted tools drop out of
    the timeline, the model cannot reach read_attachment with the stored file_id, a retired or deleted tool executes,
    or a re-issued read_file is answered without TOOL_RETIRED."""
    file_id = await _upload("sensor_trace.txt", _TRACE)
    conversation_id = await _store_pre_split_conversation(file_id)

    turn = await _chat(
        "Continue reading the sensor trace from where you stopped and tell me the final reading in the file.",
        conversation_id=conversation_id,
    )

    assert turn.conversation_id == conversation_id
    reads = [call for call in turn.named("read_attachment") if call.succeeded]
    assert reads
    assert {call.arguments["file_id"] for call in reads} == {file_id}
    _assert_no_retired_tool_ran(turn)
    assert all(call.error_type == "TOOL_RETIRED" for call in turn.calls if call.name in _RETIRED)
    assert "7741" in turn.answer

    async with _client() as client:
        timeline = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
    assert timeline.status_code == 200, timeline.text[:500]
    stored_events = {
        (event["call_name"], event["type"])
        for message in timeline.json()["messages"]
        for event in message.get("unifiedEvents", [])
        if event.get("root_call_id") == "root_pre_split" and event.get("call_name") in _DELETED
    }
    assert stored_events >= {(name, event_type) for name in _DELETED for event_type in ("start", "end")}
