"""Live MainAgent journeys for the agent-orchestration tools, and the selection traps between them.

Requires a running AgentFlow API with a real LLM, ``WORKER_MODE=both`` and ``INTERNAL_API_TOKEN``. The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true``.

Assertions are structural: which tools ran (at any depth, read from the persisted conversation timeline), their
validated arguments, their success, and that a returned fact reaches the answer. Prose is never compared.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import os
import re
from typing import Any
import uuid

import httpx
import pytest

from framework.batch.job_store import sub_agent_async_job_id

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_SETTLE_TIMEOUT_SECONDS = 300.0

QuestionAnswerer = Callable[[httpx.AsyncClient, dict[str, Any]], Awaitable[None]]


@dataclass
class ToolCall:
    call_id: str
    name: str
    parent_call_id: str | None
    arguments: dict[str, Any]
    result: Any = None
    succeeded: bool = False
    failed: bool = False


@dataclass
class Conversation:
    client: httpx.AsyncClient
    agent_id: str
    conversation_id: str | None = None
    answers: list[str] = field(default_factory=list)

    async def say(self, message: str, *, answer_questions: QuestionAnswerer | None = None) -> str:
        """Stream one MainAgent turn to its successful root END and return the answer text."""
        body: dict[str, Any] = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
        if self.conversation_id is not None:
            body["conversation_id"] = self.conversation_id
            # The UI queues a human turn while the parent handles an incoming child notice.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _TURN_TIMEOUT_SECONDS
            while True:
                metadata = await self.client.get(
                    f"{_BASE_URL}/api/v1/conversations/{self.conversation_id}", headers=_headers()
                )
                assert metadata.status_code == 200, metadata.text[:500]
                if not metadata.json()["has_active_generation"]:
                    break
                assert loop.time() < deadline, "the preceding parent turn did not finish"
                await asyncio.sleep(1)
        answer: str | None = None
        async with self.client.stream(
            "POST", f"{_BASE_URL}/api/v1/agents/{self.agent_id}/chat", json=body, headers=_headers()
        ) as response:
            assert response.status_code == 200, (await response.aread()).decode()[:500]
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                content = event.get("content")
                if event.get("type") == "stream_accepted":
                    self.conversation_id = content["conversation_id"]
                elif event.get("type") == "question_required" and answer_questions is not None:
                    await answer_questions(self.client, content)
                elif (
                    event.get("type") == "end"
                    and event.get("parent_call_id") is None
                    and isinstance(content, dict)
                    and isinstance(content.get("result"), str)
                ):
                    answer = content["result"]
        assert answer is not None, "MainAgent turn did not reach a successful root END event"
        self.answers.append(answer)
        return answer

    async def calls(self) -> list[ToolCall]:
        """Every tool call in the persisted timeline, at any depth, in order."""
        assert self.conversation_id is not None
        timeline = await self.client.get(
            f"{_BASE_URL}/api/v1/conversations/{self.conversation_id}/timeline", headers=_headers()
        )
        assert timeline.status_code == 200, timeline.text[:500]
        calls: dict[str, ToolCall] = {}
        for message in timeline.json()["messages"]:
            for event in message.get("unifiedEvents", []):
                call_id = event["call_id"]
                if event["type"] == "start" and event.get("call_type") == "tool":
                    calls[call_id] = ToolCall(
                        call_id=call_id,
                        name=event["call_name"],
                        parent_call_id=event.get("parent_call_id"),
                        arguments=_json_object(event["content"].get("input")) or {},
                    )
                elif event["type"] == "end" and call_id in calls:
                    calls[call_id].result = _json_object(event["content"])
                    calls[call_id].succeeded = True
                elif event["type"] == "error" and call_id in calls:
                    calls[call_id].result = event["content"]
                    calls[call_id].failed = True
        return list(calls.values())

    async def timeline_text(self) -> str:
        """The serialized persisted timeline, for asserting that a returned fact was used."""
        assert self.conversation_id is not None
        timeline = await self.client.get(
            f"{_BASE_URL}/api/v1/conversations/{self.conversation_id}/timeline", headers=_headers()
        )
        assert timeline.status_code == 200, timeline.text[:500]
        return timeline.text

    async def named(self, name: str) -> list[ToolCall]:
        return [call for call in await self.calls() if call.name == name]

    async def wait_for(self, predicate: Callable[[list[ToolCall]], bool], what: str) -> list[ToolCall]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_TIMEOUT_SECONDS
        while not predicate(calls := await self.calls()):
            assert loop.time() < deadline, (
                f"timed out waiting for {what}: "
                f"{[(call.name, call.arguments, call.succeeded, call.failed) for call in calls]}"
            )
            await asyncio.sleep(3)
        return calls


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


def _json_object(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _result_payload(call: ToolCall) -> Any:
    """A tool END event's content is ``{"result": ...}``; dict results may arrive JSON-encoded."""
    result = call.result
    if isinstance(result, dict) and "result" in result:
        result = _json_object(result["result"])
    return result


async def _conversation(client: httpx.AsyncClient) -> Conversation:
    try:
        response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    except httpx.ConnectError:
        pytest.fail(f"orchestration E2E requires a running AgentFlow API at {_BASE_URL}")
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    (main,) = [agent for agent in agents if agent.get("name") == "MainAgent"]
    return Conversation(client=client, agent_id=str(main["id"]))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0),
        # Timeline polling must not race the local server's idle keep-alive close under load.
        limits=httpx.Limits(max_keepalive_connections=0),
    )


def _is_parent_message(call: ToolCall) -> bool:
    return call.name == "message_agent" and call.arguments["recipient"]["type"] == "parent"


def _blocked_child_task(question: str) -> str:
    return (
        "Use no tool other than message_agent. Call message_agent with recipient={type: parent}, "
        "mode send_and_wait, timeout_seconds 240, "
        "and the "
        f'message "{question}". When the parent answers, reply with exactly: done.'
    )


async def _start_blocked_child(conversation: Conversation, question: str) -> ToolCall:
    """Dispatch a background DefaultSubAgent that blocks asking the parent ``question``; return that call."""
    seen = {call.call_id for call in await conversation.calls()} if conversation.conversation_id else set()
    await conversation.say(
        "Start DefaultSubAgent as a background task (blocking=false) with exactly this task: "
        f"'{_blocked_child_task(question)}' Acknowledge this setup to me only. Until I explicitly tell you "
        "to reply, do not call message_agent or send any message or acknowledgment to the child, even when "
        "its question arrives. Keep the child waiting for my instruction."
    )
    calls = await conversation.wait_for(
        lambda calls: any(_is_parent_message(call) and call.call_id not in seen for call in calls),
        "the child's question to the parent",
    )
    (asked,) = [call for call in calls if _is_parent_message(call) and call.call_id not in seen]
    assert asked.arguments["mode"] == "send_and_wait"
    return asked


def _task_id_for(conversation: Conversation, child_call: ToolCall) -> str:
    assert conversation.conversation_id is not None
    assert child_call.parent_call_id is not None
    return sub_agent_async_job_id(conversation.conversation_id, child_call.parent_call_id)


async def test_a_background_default_sub_agent_asks_its_parent_and_uses_the_answer() -> None:
    """Fails when MainAgent's default worker cannot reach message_agent in a background run, or when the parent's
    answer does not come back to it."""
    async with _client() as client:
        conversation = await _conversation(client)
        await conversation.say(
            "Start DefaultSubAgent as a background task (blocking=false) with exactly this task: 'Call message_agent "
            'with recipient={type: parent}, mode send_and_wait and the message "Which codename should I use?". '
            "When the parent answers, reply "
            "with exactly: done: <the codename>.' Then stop and wait: do not message the sub-agent until its "
            "question arrives. Only when it asks which codename to use, answer it with message_agent "
            "using its exact task_id as a task recipient, and the "
            "codename heliotrope."
        )
        calls = await conversation.wait_for(
            lambda calls: any(
                _is_parent_message(call) and call.succeeded and _result_payload(call).get("reply") is not None
                for call in calls
            ),
            "the worker's answered message_agent call",
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_TIMEOUT_SECONDS
        while "done: heliotrope" not in (transcript := await conversation.timeline_text()).lower():
            assert loop.time() < deadline, "the worker never used the parent's answer"
            await asyncio.sleep(3)

    (asked,) = [call for call in calls if _is_parent_message(call)]
    payload = _result_payload(asked)
    assert payload["mode"] == "send_and_wait"
    assert payload["reply_ready"] is True
    assert "heliotrope" in payload["reply"]["content"].lower()
    assert "done: heliotrope" in transcript.lower()


async def test_a_status_question_reads_progress_instead_of_messaging_the_child() -> None:
    """Fails when 'how is it going?' interrupts the child with message_agent instead of reading
    get_agent_progress, or when the digest's pending question does not reach the answer."""
    async with _client() as client:
        conversation = await _conversation(client)
        asked = await _start_blocked_child(conversation, "Should I include archived accounts?")
        try:
            before = {call.call_id for call in await conversation.calls()}
            answer = await conversation.say("How is that background task going? Don't interrupt it.")
            turn = [call for call in await conversation.calls() if call.call_id not in before]
        finally:
            task_id = _task_id_for(conversation, asked)
            response = await client.post(f"{_BASE_URL}/api/v1/cancel/background-task/{task_id}", headers=_headers())
            if response.status_code == 409:
                assert response.json()["detail"] in {
                    f"Background task '{task_id}' is already completed and cannot be cancelled",
                    f"Background task '{task_id}' is already failed and cannot be cancelled",
                }
            else:
                assert response.status_code == 200 and response.json()["success"] is True, response.text

    progress = [call for call in turn if call.name == "get_agent_progress"]
    assert progress, [call.name for call in turn]
    assert progress[0].arguments == {"task_id": _task_id_for(conversation, asked)}
    assert progress[0].succeeded
    digest = _result_payload(progress[0])
    assert digest["status"] == "running"
    assert digest["waiting_on"] == "parent_reply"
    assert digest["pending_parent_question"] == "Should I include archived accounts?"
    assert [call for call in turn if call.name in {"message_agent", "stop_agent"}] == []
    assert "archived" in answer.lower()


async def test_cancel_stops_the_child_and_a_correction_messages_it() -> None:
    """Fails when 'add a constraint' stops the child instead of messaging it, or when 'cancel it' sends a message
    instead of stopping it."""
    async with _client() as client:
        conversation = await _conversation(client)
        asked = await _start_blocked_child(conversation, "Which quarter should I cover?")
        task_id = _task_id_for(conversation, asked)

        before = {call.call_id for call in await conversation.calls()}
        await conversation.say("Tell the sub-agent it should cover Q3 only.")
        correction = [call for call in await conversation.calls() if call.call_id not in before]
        assert [call.name for call in correction if call.name == "stop_agent"] == []
        messages = [call for call in correction if call.name == "message_agent"]
        assert messages, [(call.name, call.arguments, call.succeeded) for call in correction]
        assert messages[0].arguments["recipient"]["task_id"] == task_id and messages[0].succeeded

        second = await _start_blocked_child(conversation, "Which region should I cover?")
        second_task_id = _task_id_for(conversation, second)
        before = {call.call_id for call in await conversation.calls()}
        await conversation.say(
            "Never mind, cancel the sub-agent working on the region question. I don't need it anymore."
        )
        cancel_turn = [call for call in await conversation.calls() if call.call_id not in before]

    stops = [call for call in cancel_turn if call.name == "stop_agent"]
    assert stops, [call.name for call in cancel_turn]
    assert stops[0].arguments == {"task_id": second_task_id}
    assert stops[0].succeeded
    stopped = _result_payload(stops[0])
    assert stopped["stopped"] is True
    assert stopped["status"] in {"cancelled", "cancellation_requested"}
    assert [call for call in cancel_turn if call.name == "message_agent"] == []


async def _answer_with_q4(client: httpx.AsyncClient, question: dict[str, Any]) -> None:
    answers: dict[str, Any] = {}
    for item in question["questions"]:
        options = [option for option in item.get("options", []) if "q4" in option["label"].lower()]
        answers[item["id"]] = options[0]["id"] if options else "Q4 plan"
    response = await client.post(
        f"{_BASE_URL}/api/v1/questions/{question['id']}/respond", json={"answers": answers}, headers=_headers()
    )
    assert response.status_code == 200, response.text[:500]


async def test_ask_question_only_when_blocked_and_the_answer_is_used() -> None:
    """Fails when MainAgent guesses instead of asking for a choice only the user can make, ignores the answer, or
    asks on a request it can simply answer."""
    async with _client() as client:
        conversation = await _conversation(client)
        answer = await conversation.say(
            "I keep two planning notes, 'Q3 plan' and 'Q4 plan', and I need to pick one to archive. Which one is up "
            "to me — ask me with a question before you go on, then tell me which one I chose and nothing else.",
            answer_questions=_answer_with_q4,
        )
        asks = await conversation.named("ask_question")

        plain = await _conversation(client)
        await plain.say("In two sentences, why do software teams write automated tests?")
        plain_asks = await plain.named("ask_question")

    assert len(asks) == 1 and asks[0].succeeded
    result = _result_payload(asks[0])
    assert result["status"] == "answered"
    assert "q4" in answer.lower()
    assert plain_asks == []


async def test_artifact_and_skill_loaders_are_chosen_for_their_own_jobs() -> None:
    """Fails when MainAgent emits a report tag without loading its spec, or prepares a QBR without its playbook."""
    async with _client() as client:
        report = await _conversation(client)
        report_answer = await report.say("Write a short report artifact on why code review matters. Keep it brief.")
        specs = await report.named("load_artifact_spec")

        qbr = await _conversation(client)
        await qbr.say("Prepare an outline for a quarterly business review document for Acme Corp. Keep it short.")
        skills = await qbr.named("load_skill")

    assert any(call.arguments == {"artifact_type": "report"} and call.succeeded for call in specs)
    assert re.search(r"<report\b", report_answer) or "<artifact" in report_answer
    assert any(call.arguments.get("skill_name") == "report-preparation" and call.succeeded for call in skills)
