from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts.eval import run as run_module

pytestmark = pytest.mark.unit


def _make_args(**overrides) -> argparse.Namespace:
    base = {
        "agent_id": "",
        "agent_name": None,
        "agent_selection": "single",
        "agent_scope": "roots",
        "auth_mode": "user",
        "auth_token": None,
        "m2m_tenant": None,
        "m2m_user_id": None,
        "m2m_auth0_domain": None,
        "m2m_client_id": None,
        "m2m_client_secret": None,
        "m2m_audience": None,
        "m2m_tenant_param_name": None,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


@pytest.mark.asyncio
async def test_build_auth_context_user_mode_uses_agent_endpoint():
    args = _make_args(auth_mode="user", auth_token="user-token")
    ctx = await run_module._build_auth_context(client=AsyncMock(), args=args)

    assert ctx.mode == "user"
    assert ctx.endpoint_prefix == "/api/v1/agents"
    assert ctx.headers == {"Authorization": "Bearer user-token"}


@pytest.mark.asyncio
async def test_build_auth_context_m2m_mode_mints_token_and_sets_headers(monkeypatch):
    mint_mock = AsyncMock(return_value="m2m-token")
    monkeypatch.setattr(run_module, "_mint_m2m_token", mint_mock)

    args = _make_args(
        auth_mode="m2m",
        m2m_tenant="syncly",
        m2m_user_id="auth0|runner",
        m2m_auth0_domain="syncly-dev.us.auth0.com",
        m2m_client_id="client-id",
        m2m_client_secret="client-secret",
        m2m_audience="https://agent.next.syncly-dev.net",
    )

    ctx = await run_module._build_auth_context(client=AsyncMock(), args=args)

    assert ctx.mode == "m2m"
    assert ctx.endpoint_prefix == "/internal/evals"
    assert ctx.headers["Authorization"] == "Bearer m2m-token"
    assert ctx.headers[run_module.SNC_TENANT_HEADER] == "syncly"
    assert ctx.headers[run_module.SNC_USERID_HEADER] == "auth0|runner"
    mint_mock.assert_awaited_once()
    kwargs = mint_mock.await_args.kwargs
    assert kwargs["token_url"] == "https://syncly-dev.us.auth0.com/oauth/token"
    assert kwargs["extra_payload"] == {"tenant": "syncly"}
    assert kwargs["encoding"] == "json"


class _FakeStreamResponse:
    def __init__(self) -> None:
        self.status_code = 200
        self._lines = [
            "retry: 5000",
            (
                'data: {"type":"start","parent_call_id":"root-call",'
                '"content":{"name":"RecordsAgent","role":"sub_agent"}}'
            ),
            (
                'data: {"type":"start","parent_call_id":"root-call",'
                '"content":{"name":"prepare_model_stream","role":"phase"}}'
            ),
            ('data: {"type":"start","parent_call_id":"root-call","content":{"name":"search_records","role":"tool"}}'),
            'data: {"type":"start","parent_call_id":"root-call","content":{"name":"agent.reflect","role":"task"}}',
            'data: {"type":"delta","content":"done"}',
            (
                'data: {"type":"end","content":{"result":"done","input_tokens":7,"output_tokens":11,'
                '"total_cost":0.0123,"models_used":["openai/gpt-5.4"]}}'
            ),
        ]

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def aread(self) -> bytes:
        return b""

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeClient:
    def __init__(self) -> None:
        self.last_stream: dict | None = None

    def stream(self, method: str, url: str, json: dict, headers: dict, timeout):  # noqa: A002
        self.last_stream = {"method": method, "url": url, "json": json, "headers": headers, "timeout": timeout}
        return _FakeStreamResponse()


@pytest.mark.asyncio
async def test_replay_turn_uses_internal_eval_endpoint_for_m2m_mode():
    client = _FakeClient()
    ctx = run_module.AuthContext(
        mode="m2m",
        endpoint_prefix="/internal/evals",
        headers={
            "Authorization": "Bearer m2m-token",
            run_module.SNC_TENANT_HEADER: "syncly",
            run_module.SNC_USERID_HEADER: "auth0|runner",
        },
    )

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.next.syncly-dev.net/",
        auth_context=ctx,
        agent_id="agent-123",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id="conv-123",
        user_message="hello",
        eval_id="eval-1",
        turn_index=0,
        run_index=0,
        tag="scheduled",
        model=None,
        temperature=None,
    )

    assert client.last_stream is not None
    assert client.last_stream["method"] == "POST"
    assert client.last_stream["url"] == "https://agent.next.syncly-dev.net/internal/evals/agent-123/chat"
    assert client.last_stream["json"]["stream"] is True
    assert client.last_stream["json"]["client_timezone"] == "UTC"
    assert "debug" not in client.last_stream["json"]
    assert client.last_stream["headers"]["Authorization"] == "Bearer m2m-token"
    assert client.last_stream["headers"][run_module.SNC_TENANT_HEADER] == "syncly"
    assert client.last_stream["headers"][run_module.SNC_USERID_HEADER] == "auth0|runner"
    assert result.agent_id == "agent-123"
    assert result.agent_name == "MainAgent"
    assert result.root_agent_name == "MainAgent"
    assert result.turn_target_agent_name == "MainAgent"
    assert result.response == "done"
    assert result.status == "scheduled"
    assert result.direct_tool_calls == ["search_records"]
    assert result.sub_agent_calls == ["RecordsAgent"]
    assert result.task_calls == ["agent.reflect"]
    assert result.tool_calls == ["RecordsAgent", "search_records", "agent.reflect"]


@pytest.mark.asyncio
async def test_replay_turn_preserves_duplicate_tool_calls(tmp_path: Path):
    client = _RecordingStreamClient(
        [
            [
                'data: {"type":"start","parent_call_id":"root","content":{"name":"create_task","role":"tool"}}',
                'data: {"type":"start","parent_call_id":"root","content":{"name":"create_task","role":"tool"}}',
                'data: {"type":"end","content":{"result":"done"}}',
            ]
        ]
    )

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.example",
        auth_context=run_module.AuthContext(mode="user"),
        agent_id="agent-1",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id=None,
        user_message="create two tasks",
        eval_id="scenario",
        turn_index=0,
        run_index=0,
        tag="test",
        model=None,
        temperature=None,
    )

    assert result.direct_tool_calls == ["create_task", "create_task"]
    assert result.tool_calls == ["create_task", "create_task"]

    run_log_path = tmp_path / "run.log"
    run_module._append_run_log(str(run_log_path), result)
    run_log_text = run_log_path.read_text(encoding="utf-8")
    assert "tools_called: create_task, create_task\n" in run_log_text
    assert "direct_tool_calls: create_task, create_task\n" in run_log_text


@pytest.mark.asyncio
async def test_replay_turn_sends_configurable_client_timezone():
    client = _FakeClient()
    ctx = run_module.AuthContext(mode="user", endpoint_prefix="/api/v1/agents", headers={})

    await run_module._replay_turn(
        client=client,
        base_url="https://agent.example",
        auth_context=ctx,
        agent_id="agent-123",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id=None,
        user_message="hello",
        eval_id="eval-1",
        turn_index=0,
        run_index=0,
        tag="scheduled",
        model=None,
        temperature=None,
        client_timezone="America/New_York",
    )

    assert client.last_stream is not None
    assert client.last_stream["json"]["client_timezone"] == "America/New_York"


def test_parse_model_target_splits_encoded_reasoning_effort():
    assert run_module.parse_model_target("openai/gpt-5.4@high") == ("openai/gpt-5.4", "high")
    assert run_module.parse_model_target("openai/gpt-5.4") == ("openai/gpt-5.4", None)
    assert run_module.parse_model_target("openrouter/meta-llama/llama-3.3-70b-instruct") == (
        "openrouter/meta-llama/llama-3.3-70b-instruct",
        None,
    )


def test_resolve_model_target_rejects_conflicting_reasoning_effort():
    with pytest.raises(ValueError, match="Conflicting reasoning effort"):
        run_module.resolve_model_target("openai/gpt-5.4@high", "low")


def test_resolve_model_target_accepts_encoded_or_explicit_effort():
    assert run_module.resolve_model_target("openai/gpt-5.4@high", None) == ("openai/gpt-5.4", "high")
    assert run_module.resolve_model_target("openai/gpt-5.4", "low") == ("openai/gpt-5.4", "low")


@pytest.mark.asyncio
async def test_replay_turn_sends_reasoning_effort_and_records_encoded_model():
    client = _FakeClient()
    ctx = run_module.AuthContext(mode="user", endpoint_prefix="/api/v1/agents", headers={})

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.example",
        auth_context=ctx,
        agent_id="agent-123",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id=None,
        user_message="hello",
        eval_id="eval-1",
        turn_index=0,
        run_index=0,
        tag="scheduled",
        model="openai/gpt-5.4",
        temperature=None,
        reasoning_effort="high",
    )

    assert client.last_stream is not None
    assert client.last_stream["json"]["model"] == "openai/gpt-5.4"
    assert client.last_stream["json"]["reasoning_effort"] == "high"
    assert result.model == "openai/gpt-5.4@high"


class _EventStreamResponse(_FakeStreamResponse):
    def __init__(self, lines: list[str]) -> None:
        self.status_code = 200
        self._lines = lines


class _RecordingStreamClient:
    def __init__(self, responses: list[list[str]]) -> None:
        self.responses = responses
        self.streams: list[dict] = []

    def stream(self, method: str, url: str, json: dict, headers: dict, timeout):  # noqa: A002
        self.streams.append({"method": method, "url": url, "json": json, "headers": headers, "timeout": timeout})
        return _EventStreamResponse(self.responses[len(self.streams) - 1])


@pytest.mark.asyncio
async def test_replay_turn_captures_full_event_stream_and_server_conversation_id(tmp_path: Path):
    nested_payload = {"phase": "llm_request", "details": {"prompt": "x" * 20_000}}
    raw_events = [
        {
            "type": "stream_accepted",
            "content": {"conversation_id": "server-conv", "message_id": "server-message"},
        },
        {
            "type": "start",
            "call_id": "child",
            "parent_call_id": "root",
            "content": {
                "name": "tool",
                "role": "tool",
                "conversation_id": "unrelated-tool-conversation",
            },
        },
        {"type": "trace", "call_id": "child", "parent_call_id": "root", "content": nested_payload},
        {"type": "delta", "call_id": "child", "parent_call_id": "root", "content": "tool progress"},
        {"type": "end", "call_id": "child", "parent_call_id": "root", "content": {"result": "nested"}},
        {"type": "error", "call_id": "child", "parent_call_id": "root", "content": {"error_message": "nested error"}},
        {"type": "delta", "call_id": "root", "content": "First useful answer text."},
        {
            "type": "end",
            "call_id": "root",
            "content": {
                "result": "complete",
                "input_tokens": 12,
                "output_tokens": 34,
                "total_cost": 0.5,
                "models_used": ["model-x"],
            },
        },
    ]
    client = _RecordingStreamClient([[f"data: {json.dumps(event)}" for event in raw_events]])

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.example",
        auth_context=run_module.AuthContext(mode="user"),
        agent_id="agent-1",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id=None,
        user_message="hello",
        eval_id="scenario",
        turn_index=0,
        run_index=0,
        tag="test",
        model=None,
        temperature=None,
    )

    assert "conversation_id" not in client.streams[0]["json"]
    assert "debug" not in client.streams[0]["json"]
    assert result.conversation_id == "server-conv"
    assert result.message_id.startswith("eval_msg_")
    assert result.events == raw_events
    assert result.model == "model-x"
    assert result.tokens_in == 12
    assert result.tokens_out == 34
    assert result.ttft_ms is not None
    assert 0 <= result.ttft_ms <= result.latency_ms
    assert result.error is None

    results_path = tmp_path / "results.tsv"
    run_module._write_tsv_header(str(results_path))
    run_module._append_tsv_row(str(results_path), result, "description")
    lines = results_path.read_text(encoding="utf-8").splitlines()
    assert len(lines[0].split("\t")) == len(lines[1].split("\t"))
    assert "ttft_ms" in lines[0]

    trace_path = tmp_path / "trace.jsonl"
    run_module._append_trace_jsonl(str(trace_path), result)
    persisted = json.loads(trace_path.read_text(encoding="utf-8"))
    assert persisted["user_input"] == "hello"
    assert persisted["final_response"] == "complete"
    assert persisted["events"] == raw_events
    assert persisted["events"][2]["content"]["details"]["prompt"] == "x" * 20_000
    assert persisted["metrics"]["ttft_ms"] == result.ttft_ms


@pytest.mark.asyncio
async def test_replay_turn_does_not_count_nested_deltas_as_ttft():
    events = [
        {"type": "delta", "call_id": "child", "parent_call_id": "root", "content": "tool progress"},
        {"type": "end", "call_id": "root", "content": {"result": "complete"}},
    ]
    client = _RecordingStreamClient([[f"data: {json.dumps(event)}" for event in events]])

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.example",
        auth_context=run_module.AuthContext(mode="user"),
        agent_id="agent-1",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id=None,
        user_message="hello",
        eval_id="scenario",
        turn_index=0,
        run_index=0,
        tag="test",
        model=None,
        temperature=None,
    )

    assert result.response == "complete"
    assert result.ttft_ms is None


@pytest.mark.asyncio
async def test_replay_turn_continues_with_server_created_conversation():
    first_events = [
        'data: {"type":"start","call_id":"root","content":{"conversation_id":"created-conv"}}',
        'data: {"type":"end","content":{"result":"first"}}',
    ]
    second_events = ['data: {"type":"end","content":{"result":"second"}}']
    client = _RecordingStreamClient([first_events, second_events])
    kwargs = {
        "client": client,
        "base_url": "https://agent.example",
        "auth_context": run_module.AuthContext(mode="user"),
        "agent_id": "agent-1",
        "agent_name": "MainAgent",
        "root_agent_name": "MainAgent",
        "eval_id": "scenario",
        "run_index": 0,
        "tag": "test",
        "model": None,
        "temperature": None,
    }

    first = await run_module._replay_turn(
        **kwargs,
        conversation_id=None,
        user_message="first",
        turn_index=0,
    )
    second = await run_module._replay_turn(
        **kwargs,
        conversation_id=first.conversation_id,
        user_message="second",
        turn_index=1,
    )

    assert "conversation_id" not in client.streams[0]["json"]
    assert client.streams[1]["json"]["conversation_id"] == "created-conv"
    assert second.conversation_id == "created-conv"


@pytest.mark.asyncio
async def test_replay_turn_preserves_root_error_as_turn_failure():
    client = _RecordingStreamClient(
        [
            [
                'data: {"type":"stream_accepted","content":{"conversation_id":"created-conv"}}',
                'data: {"type":"error","content":{"error_message":"root failed"}}',
            ]
        ]
    )

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.example",
        auth_context=run_module.AuthContext(mode="user"),
        agent_id="agent-1",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id=None,
        user_message="hello",
        eval_id="scenario",
        turn_index=0,
        run_index=0,
        tag="test",
        model=None,
        temperature=None,
    )

    assert result.error == "root failed"
    assert result.status == "crash"


def test_eval_environment_header_uses_protected_internal_eval_chat():
    m2m = run_module.AuthContext(
        mode="m2m",
        endpoint_prefix="/internal/evals",
        headers={"Authorization": "Bearer token"},
    )
    eval_context = run_module._with_eval_environment(m2m, "demo")
    assert eval_context.headers[run_module.EVAL_ENVIRONMENT_HEADER] == "demo"

    local_dev = run_module.AuthContext(
        mode="none",
        endpoint_prefix="/api/v1/agents",
        headers={},
    )
    with pytest.raises(ValueError, match="--allow-unauthenticated-eval-environment"):
        run_module._with_eval_environment(local_dev, "demo")

    local_eval_context = run_module._with_eval_environment(local_dev, "demo", allow_unauthenticated=True)
    assert local_eval_context.mode == "none"
    assert local_eval_context.endpoint_prefix == "/internal/evals"
    assert local_eval_context.headers == {run_module.EVAL_ENVIRONMENT_HEADER: "demo"}

    user = run_module.AuthContext(
        mode="user",
        endpoint_prefix="/api/v1/agents",
        headers={"Authorization": "Bearer user"},
    )
    with pytest.raises(ValueError, match="requires scoped M2M auth"):
        run_module._with_eval_environment(user, "demo")


def test_agent_lookup_uses_rewritten_local_eval_endpoint():
    context = run_module.AuthContext(
        mode="none",
        endpoint_prefix="/internal/evals",
        headers={run_module.EVAL_ENVIRONMENT_HEADER: "demo"},
    )

    endpoint, headers = run_module._headers_for_agent_lookup(context)

    assert endpoint == "/internal/evals/agents"
    assert headers == {run_module.EVAL_ENVIRONMENT_HEADER: "demo"}


class _BrokenStreamResponse(_FakeStreamResponse):
    async def aiter_lines(self):
        yield 'data: {"type":"delta","content":"partial reply"}'
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


class _BrokenStreamClient(_FakeClient):
    def stream(self, method: str, url: str, json: dict, headers: dict, timeout):  # noqa: A002
        self.last_stream = {"method": method, "url": url, "json": json, "headers": headers, "timeout": timeout}
        return _BrokenStreamResponse()


@pytest.mark.asyncio
async def test_replay_turn_records_truncated_sse_stream_as_eval_error():
    client = _BrokenStreamClient()
    ctx = run_module.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={"Authorization": "Bearer x"})

    result = await run_module._replay_turn(
        client=client,
        base_url="https://agent.next.syncly-dev.net/",
        auth_context=ctx,
        agent_id="agent-123",
        agent_name="MainAgent",
        root_agent_name="MainAgent",
        conversation_id="conv-123",
        user_message="hello",
        eval_id="eval-1",
        turn_index=0,
        run_index=0,
        tag="scheduled",
        model=None,
        temperature=None,
    )

    assert result.response == "partial reply"
    assert result.status == "scheduled"
    assert result.error is not None
    assert "HTTP stream error" in result.error
    assert "complete message body" in result.error


class _FakeListAgentsResponse:
    status_code = 200
    text = ""

    @staticmethod
    def json() -> dict:
        return {
            "agents": [
                {"id": "a-main", "name": "MainAgent"},
                {"id": "a-records", "name": "RecordsAgent"},
            ]
        }


class _FakeListAgentsClient:
    def __init__(self) -> None:
        self.last_get: dict | None = None

    async def get(self, url: str, headers: dict, timeout: float):
        self.last_get = {"url": url, "headers": headers, "timeout": timeout}
        return _FakeListAgentsResponse()


@pytest.mark.asyncio
async def test_list_available_agents_uses_internal_endpoint_for_m2m():
    client = _FakeListAgentsClient()
    auth_ctx = run_module.AuthContext(
        mode="m2m",
        endpoint_prefix="/internal/evals",
        headers={"Authorization": "Bearer token", run_module.SNC_TENANT_HEADER: "syncly"},
    )

    agents = await run_module._list_available_agents(client, "https://agent.next.syncly-dev.net", auth_ctx)

    assert [a.id for a in agents] == ["a-main", "a-records"]
    assert [a.name for a in agents] == ["MainAgent", "RecordsAgent"]
    assert client.last_get is not None
    assert client.last_get["url"] == "https://agent.next.syncly-dev.net/internal/evals/agents"


@pytest.mark.asyncio
async def test_list_available_agents_uses_internal_endpoint_for_local_eval_mode():
    client = _FakeListAgentsClient()
    auth_ctx = run_module.AuthContext(
        mode="none",
        endpoint_prefix="/internal/evals",
        headers={run_module.EVAL_ENVIRONMENT_HEADER: "demo"},
    )

    agents = await run_module._list_available_agents(client, "http://localhost:8002", auth_ctx)

    assert [a.id for a in agents] == ["a-main", "a-records"]
    assert client.last_get is not None
    assert client.last_get["url"] == "http://localhost:8002/internal/evals/agents"
    assert client.last_get["headers"] == {run_module.EVAL_ENVIRONMENT_HEADER: "demo"}


@pytest.mark.asyncio
async def test_list_available_agents_can_include_subagents_for_m2m():
    client = _FakeListAgentsClient()
    auth_ctx = run_module.AuthContext(
        mode="m2m",
        endpoint_prefix="/internal/evals",
        headers={"Authorization": "Bearer token", run_module.SNC_TENANT_HEADER: "syncly"},
    )

    await run_module._list_available_agents(
        client,
        "https://agent.next.syncly-dev.net",
        auth_ctx,
        include_subagents=True,
    )

    assert client.last_get is not None
    assert client.last_get["url"] == "https://agent.next.syncly-dev.net/internal/evals/agents?include_subagents=true"


@pytest.mark.asyncio
async def test_resolve_run_targets_all_mode_returns_all_agents():
    client = AsyncMock()
    client.get.return_value = _FakeListAgentsResponse()
    auth_ctx = run_module.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={"Authorization": "x"})

    datasets = [run_module.EvalDataset(id="eval_1", source_conversation_id="c1", turns=[])]
    all_agents, roots, _, _ = await run_module._resolve_run_targets(
        client=client,
        base_url="https://agent.next.syncly-dev.net",
        auth_context=auth_ctx,
        agent_scope="roots",
        selection="all",
        explicit_agent_id=None,
        explicit_agent_name=None,
        datasets=datasets,
    )

    assert len(all_agents) == 2
    assert len(roots) == 2
    assert {agent.name for agent in roots} == {"MainAgent", "RecordsAgent"}


@pytest.mark.asyncio
async def test_resolve_run_targets_all_with_no_overrides_falls_back_to_main_agent():
    client = AsyncMock()
    client.get.return_value = _FakeListAgentsResponse()
    auth_ctx = run_module.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={"Authorization": "x"})

    datasets = [
        run_module.EvalDataset(
            id="eval_1",
            source_conversation_id="c1",
            agent=None,
            turns=[{"user_message": "hello", "agent": None}],
        )
    ]
    all_agents, root_targets, by_id, by_name = await run_module._resolve_run_targets(
        client=client,
        base_url="https://agent.next.syncly-dev.net",
        auth_context=auth_ctx,
        agent_scope="roots",
        selection="all",
        explicit_agent_id=None,
        explicit_agent_name=None,
        datasets=datasets,
    )

    dataset_root = run_module._resolve_dataset_root_target(
        dataset=datasets[0],
        by_id=by_id,
        by_name=by_name,
    )
    assert len(all_agents) == 2
    assert len(root_targets) == 2
    assert dataset_root.name == "MainAgent"


@pytest.mark.asyncio
async def test_resolve_run_targets_single_with_explicit_agent_id_skips_catalog_lookup():
    client = AsyncMock()
    auth_ctx = run_module.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={"Authorization": "x"})
    datasets = [run_module.EvalDataset(id="eval_1", source_conversation_id="c1", agent="MainAgent", turns=[])]

    all_agents, root_targets, by_id, by_name = await run_module._resolve_run_targets(
        client=client,
        base_url="https://agent.next.syncly-dev.net",
        auth_context=auth_ctx,
        agent_scope="roots",
        selection="single",
        explicit_agent_id="agent-123",
        explicit_agent_name="MainAgent",
        datasets=datasets,
    )

    assert [agent.id for agent in all_agents] == ["agent-123"]
    assert [agent.name for agent in root_targets] == ["MainAgent"]
    assert by_id["agent-123"].name == "MainAgent"
    assert by_name["mainagent"].id == "agent-123"
    client.get.assert_not_called()


class _FakeMintResponse:
    status_code = 200
    text = ""

    @staticmethod
    def json() -> dict:
        return {"access_token": "token-123"}


class _FakeMintClient:
    def __init__(self) -> None:
        self.last_post: dict | None = None

    async def post(self, url: str, **kwargs):
        # Accept either `json=` (json encoding) or `data=` (form encoding);
        # whichever caller used, surface the body under the key actually sent
        # so tests can assert wire-format choice.
        body = kwargs.get("json") if "json" in kwargs else kwargs.get("data")
        encoding = "json" if "json" in kwargs else "form"
        self.last_post = {
            "url": url,
            "body": body,
            "encoding": encoding,
            "headers": kwargs.get("headers"),
            "timeout": kwargs.get("timeout"),
        }
        return _FakeMintResponse()


_TOKEN_URL = "https://auth.syncly-dev.net/oauth/token"


@pytest.mark.asyncio
async def test_mint_m2m_token_form_encoded_omits_optional_fields():
    client = _FakeMintClient()

    token = await run_module._mint_m2m_token(
        client,
        token_url=_TOKEN_URL,
        client_id="cid",
        client_secret="secret",
        audience="https://agent.next.syncly-dev.net",
    )

    assert token == "token-123"
    assert client.last_post is not None
    assert client.last_post["encoding"] == "form"
    body = client.last_post["body"]
    assert body["grant_type"] == "client_credentials"
    assert "scope" not in body
    assert "tenant" not in body


@pytest.mark.asyncio
async def test_mint_m2m_token_form_encoded_forwards_scope():
    client = _FakeMintClient()

    await run_module._mint_m2m_token(
        client,
        token_url=_TOKEN_URL,
        client_id="cid",
        client_secret="secret",
        audience="https://agent.next.syncly-dev.net",
        scope="agentflow:evals:agents agentflow:evals:chat",
    )

    assert client.last_post is not None
    assert client.last_post["body"]["scope"] == "agentflow:evals:agents agentflow:evals:chat"


@pytest.mark.asyncio
async def test_mint_m2m_token_json_encoding_includes_extra_payload():
    client = _FakeMintClient()

    await run_module._mint_m2m_token(
        client,
        token_url=_TOKEN_URL,
        client_id="cid",
        client_secret="secret",
        audience="https://agent.next.syncly-dev.net",
        extra_payload={"tenant": "syncly"},
        encoding="json",
    )

    assert client.last_post is not None
    assert client.last_post["encoding"] == "json"
    assert client.last_post["body"]["tenant"] == "syncly"


@pytest.mark.asyncio
async def test_mint_m2m_token_raises_on_non_200():
    class _ErrorResponse:
        status_code = 401
        text = "unauthorized"

        @staticmethod
        def json() -> dict:
            return {}

    class _ErrorClient:
        async def post(self, url: str, **kwargs):
            return _ErrorResponse()

    with pytest.raises(ValueError, match="HTTP 401"):
        await run_module._mint_m2m_token(
            _ErrorClient(),
            token_url=_TOKEN_URL,
            client_id="cid",
            client_secret="secret",
            audience="aud",
        )


@pytest.mark.asyncio
async def test_mint_m2m_token_raises_on_httpx_error():
    class _RaisingClient:
        async def post(self, url: str, **kwargs):
            raise httpx.ConnectError("dns failure")

    with pytest.raises(ValueError, match="dns failure"):
        await run_module._mint_m2m_token(
            _RaisingClient(),
            token_url=_TOKEN_URL,
            client_id="cid",
            client_secret="secret",
            audience="aud",
        )


@pytest.mark.asyncio
async def test_mint_m2m_token_raises_when_access_token_missing():
    class _NoTokenResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json() -> dict:
            return {"id_token": "irrelevant"}

    class _NoTokenClient:
        async def post(self, url: str, **kwargs):
            return _NoTokenResponse()

    with pytest.raises(ValueError, match="missing access_token"):
        await run_module._mint_m2m_token(
            _NoTokenClient(),
            token_url=_TOKEN_URL,
            client_id="cid",
            client_secret="secret",
            audience="aud",
        )
