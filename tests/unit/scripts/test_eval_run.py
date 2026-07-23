from __future__ import annotations

import argparse
from unittest.mock import AsyncMock

import pytest

from scripts.eval import run as eval_run, upload as eval_upload

pytestmark = [pytest.mark.unit]


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


def _args(**overrides):
    defaults = {
        "auth_mode": "auto",
        "auth_token": None,
        "m2m_client_id": None,
        "m2m_client_secret": None,
        "m2m_audience": None,
        "m2m_scope": None,
        "m2m_token_url": None,
        "m2m_tenant": None,
        "m2m_user_id": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_dataset_sources_are_required_and_mutually_exclusive() -> None:
    parser = eval_run._build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args([])
    with pytest.raises(SystemExit):
        parser.parse_args(["--dataset", "hosted", "--dataset-file", "local.json"])

    assert parser.parse_args(["--dataset", "hosted"]).dataset == "hosted"
    assert parser.parse_args(["--dataset-file", "local.json"]).dataset_file == "local.json"
    assert parser.parse_args(["--dataset", "hosted", "--concurrency", "4"]).concurrency == 4
    assert parser.parse_args(
        [
            "--dataset-file",
            "local.json",
            "--fixture-set",
            "demo",
            "--auth-mode",
            "none",
            "--allow-unauthenticated-fixtures",
        ]
    ).allow_unauthenticated_fixtures


def test_non_tsv_output_uses_consistent_trace_sidecar_stem() -> None:
    results_path = "tmp/evals/custom-output.json"
    run_log_path = eval_run._run_log_path_for_results(results_path)

    assert run_log_path == "tmp/evals/custom-output.log"
    assert eval_run._trace_path_for_results(results_path) == "tmp/evals/custom-output.traces.jsonl"
    assert eval_upload._trace_sidecar_for_run_log(run_log_path) == "tmp/evals/custom-output.traces.jsonl"


def test_missing_conversation_id_fails_before_followup_turn() -> None:
    from scripts.eval.models import EvalRunResult

    result = EvalRunResult(
        eval_id="multi_turn",
        turn_index=0,
        user_message="first",
        response="completed first turn",
        status="baseline",
    )

    assert eval_run._enforce_conversation_continuity(result, has_followup_turn=True) is False
    assert result.status == "crash"
    assert result.error == "Server did not return a conversation_id required for the next turn"


@pytest.mark.asyncio
async def test_resolve_agent_id_falls_back_to_static_id_on_catalog_failure() -> None:
    client = AsyncMock()
    client.get = AsyncMock(return_value=_FakeResponse(500, {}))

    agent_id = await eval_run._resolve_agent_id(client, "http://localhost:8000", "MainAgent", None)

    assert agent_id == eval_run.STATIC_AGENT_IDS_BY_NAME["MainAgent"]


@pytest.mark.asyncio
async def test_resolve_agent_id_prefers_catalog_response_over_static_fallback() -> None:
    client = AsyncMock()
    client.get = AsyncMock(return_value=_FakeResponse(200, [{"name": "MainAgent", "id": "catalog-main-agent"}]))

    agent_id = await eval_run._resolve_agent_id(client, "http://localhost:8000", "MainAgent", None)

    assert agent_id == "catalog-main-agent"


@pytest.mark.asyncio
async def test_resolve_eval_auth_auto_prefers_m2m_when_configured(monkeypatch) -> None:
    monkeypatch.setenv("EVAL_M2M_CLIENT_ID", "client-id")
    monkeypatch.setenv("EVAL_M2M_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("EVAL_M2M_TENANT", "tenant-good")
    monkeypatch.setenv("EVAL_M2M_USER_ID", "service-user")
    monkeypatch.setenv("AUTH0_DOMAIN", "auth.example.com")
    monkeypatch.setenv("AUTH0_AUDIENCE", "https://api.example.com/")

    client = AsyncMock()
    client.post = AsyncMock(return_value=_FakeResponse(200, {"access_token": "machine-token"}))

    auth = await eval_run._resolve_eval_auth(client, _args())

    assert auth.mode == "m2m"
    assert auth.token == "machine-token"
    assert auth.headers == {"snc-tenant": "tenant-good", "snc-userid": "service-user"}
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_eval_auth_user_mode_uses_bearer_token() -> None:
    client = AsyncMock()
    client.post = AsyncMock()

    auth = await eval_run._resolve_eval_auth(client, _args(auth_mode="user", auth_token="user-token"))

    assert auth.mode == "user"
    assert auth.token == "user-token"
    assert auth.headers == {}
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_eval_auth_explicit_m2m_requires_complete_config(monkeypatch) -> None:
    for key in (
        "EVAL_M2M_TOKEN",
        "EVAL_M2M_CLIENT_ID",
        "EVAL_M2M_CLIENT_SECRET",
        "EVAL_M2M_AUDIENCE",
        "EVAL_M2M_SCOPE",
        "EVAL_M2M_TENANT",
        "EVAL_M2M_USER_ID",
        "AUTH0_M2M_TOKEN_URL",
        "AUTH0_M2M_CLIENT_ID",
        "AUTH0_M2M_CLIENT_SECRET",
        "AUTH0_M2M_AUDIENCE",
        "AUTH0_M2M_ISSUER",
        "AUTH0_DOMAIN",
        "AUTH0_AUDIENCE",
        "AUTH0_CLIENT_ID",
        "AUTH0_CLIENT_SECRET",
        "AGENTFLOW_M2M_AUTH0_DOMAIN",
        "AGENTFLOW_M2M_AUTH0_CLIENT_ID",
        "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET",
        "AGENTFLOW_M2M_AUTH0_AUDIENCE",
    ):
        monkeypatch.delenv(key, raising=False)

    client = AsyncMock()
    client.post = AsyncMock()

    with pytest.raises(ValueError, match="M2M auth mode requires"):
        await eval_run._resolve_eval_auth(client, _args(auth_mode="m2m"))


def test_build_request_headers_includes_machine_context() -> None:
    auth = eval_run.EvalRequestAuth(
        mode="m2m",
        token="machine-token",
        headers={"snc-tenant": "tenant-good", "snc-userid": "service-user"},
    )

    headers = eval_run._build_request_headers(auth)

    assert headers["Authorization"] == "Bearer machine-token"
    assert headers["snc-tenant"] == "tenant-good"
    assert headers["snc-userid"] == "service-user"


def test_results_tsv_always_emits_run_index_on_default_repeat(tmp_path) -> None:
    """The default --repeat 1 path must write run_index=0 so the judge never KeyErrors."""
    from scripts.eval.models import EvalRunResult
    from scripts.eval.utils import parse_scored_tsv, run_log_key

    results_path = tmp_path / "results.tsv"
    eval_run._write_tsv_header(str(results_path))
    result = EvalRunResult(
        eval_id="scenario_a__root_mainagent",
        turn_index=0,
        run_index=0,
        agent_id="agent-1",
        agent_name="MainAgent",
        user_message="hi",
    )
    eval_run._append_tsv_row(str(results_path), result, "desc")

    rows = parse_scored_tsv(str(results_path))
    assert rows[0]["run_index"] == "0"
    assert rows[0]["eval_id"] == "scenario_a__root_mainagent_t0"

    log_path = tmp_path / "results.log"
    eval_run._append_run_log(str(log_path), result)
    assert run_log_key("scenario_a__root_mainagent_t0", 0) in log_path.read_text(encoding="utf-8")


def test_extract_conversation_run_id_from_stream_run_started() -> None:
    events = [
        {"type": "stream_accepted", "content": {}},
        {
            "type": "stream_run_started",
            "content": {"conversation_run_id": "run_abc123"},
        },
    ]
    assert eval_run._extract_conversation_run_id(events) == "run_abc123"


def test_trace_record_includes_run_context() -> None:
    from scripts.eval.models import EvalRunResult

    result = EvalRunResult(
        eval_id="scenario",
        turn_index=0,
        user_message="hello",
        conversation_run_id="run_abc123",
        run_context={
            "id": "run_abc123",
            "status": "cancelled",
            "guardrails": {"evaluations": {"prompt:background": {"status": "blocked"}}},
        },
    )
    record = eval_run._trace_record(result)
    assert record["conversation_run_id"] == "run_abc123"
    assert record["run_context"]["guardrails"]["evaluations"]["prompt:background"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_enrich_result_run_context_attaches_guardrails(monkeypatch) -> None:
    from scripts.eval.models import EvalRunResult

    result = EvalRunResult(
        eval_id="scenario",
        turn_index=0,
        user_message="hello",
        events=[{"type": "stream_run_started", "content": {"conversation_run_id": "run_xyz"}}],
    )
    auth = eval_run.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={})

    async def _fake_fetch(*_args, **_kwargs):
        return {
            "id": "run_xyz",
            "conversation_id": "conv_1",
            "status": "cancelled",
            "guardrails": {
                "evaluations": {
                    "prompt:background": {
                        "status": "blocked",
                        "label": "sensitive_email_content_request",
                        "triggered_guardrail_ids": ["pii_detection"],
                    }
                }
            },
        }

    monkeypatch.setattr(eval_run, "_fetch_eval_conversation_run_context", _fake_fetch)
    await eval_run._enrich_result_run_context(AsyncMock(), "http://localhost:8000", auth, result)

    assert result.conversation_run_id == "run_xyz"
    assert result.run_context["status"] == "cancelled"
    assert result.run_context["guardrails"]["evaluations"]["prompt:background"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_fetch_eval_conversation_run_context_retries_transient_errors(monkeypatch) -> None:
    auth = eval_run.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={})
    good_payload = {
        "id": "run_xyz",
        "conversation_id": "conv_1",
        "status": "cancelled",
        "guardrails": {"evaluations": {"prompt:background": {"status": "blocked"}}},
    }
    responses = [
        _FakeResponse(503, {}),
        _FakeResponse(200, good_payload),
    ]

    class FakeClient:
        def __init__(self) -> None:
            self._index = 0

        async def get(self, *_args, **_kwargs):
            resp = responses[self._index]
            self._index += 1
            return resp

    monkeypatch.setattr(eval_run, "_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS", 0)
    result = await eval_run._fetch_eval_conversation_run_context(
        FakeClient(),
        "http://localhost:8000",
        auth,
        "run_xyz",
    )

    assert result == good_payload


@pytest.mark.asyncio
async def test_fetch_eval_conversation_run_context_exits_early_without_guardrails(monkeypatch) -> None:
    auth = eval_run.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={})
    completed_payload = {
        "id": "run_xyz",
        "conversation_id": "conv_1",
        "status": "completed",
    }

    class FakeClient:
        async def get(self, *_args, **_kwargs):
            return _FakeResponse(200, completed_payload)

    class SteppingPerfCounter:
        def __init__(self, values: list[float]) -> None:
            self._values = values
            self._index = 0

        def __call__(self) -> float:
            if self._index < len(self._values):
                value = self._values[self._index]
                self._index += 1
                return value
            return self._values[-1]

    # perf_counter call order: deadline, while-check, terminal_at stamp,
    # while-check again, settle elapsed check.
    monkeypatch.setattr(
        eval_run.time,
        "perf_counter",
        SteppingPerfCounter([0.0, 0.0, 0.0, 3.0, 3.0]),
    )
    monkeypatch.setattr(eval_run, "_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(eval_run, "_GUARDRAIL_ENRICH_TERMINAL_SETTLE_SECONDS", 2.5)

    result = await eval_run._fetch_eval_conversation_run_context(
        FakeClient(),
        "http://localhost:8000",
        auth,
        "run_xyz",
    )

    assert result == completed_payload


@pytest.mark.asyncio
async def test_fetch_eval_conversation_run_context_waits_for_late_guardrail_metadata(monkeypatch) -> None:
    auth = eval_run.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={})
    cancelled_payload = {
        "id": "run_xyz",
        "conversation_id": "conv_1",
        "status": "cancelled",
    }
    blocked_payload = {
        **cancelled_payload,
        "guardrails": {"evaluations": {"prompt:background": {"status": "blocked"}}},
    }
    responses = [
        _FakeResponse(200, cancelled_payload),
        _FakeResponse(200, blocked_payload),
    ]

    class FakeClient:
        def __init__(self) -> None:
            self._index = 0

        async def get(self, *_args, **_kwargs):
            resp = responses[self._index]
            self._index += 1
            return resp

    monkeypatch.setattr(eval_run, "_GUARDRAIL_ENRICH_POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(eval_run, "_GUARDRAIL_ENRICH_TERMINAL_SETTLE_SECONDS", 2.5)

    result = await eval_run._fetch_eval_conversation_run_context(
        FakeClient(),
        "http://localhost:8000",
        auth,
        "run_xyz",
    )

    assert result == blocked_payload


@pytest.mark.asyncio
async def test_enrich_result_run_context_swallows_fetch_errors(monkeypatch) -> None:
    from scripts.eval.models import EvalRunResult

    result = EvalRunResult(
        eval_id="scenario",
        turn_index=0,
        user_message="hello",
        events=[{"type": "stream_run_started", "content": {"conversation_run_id": "run_xyz"}}],
    )
    auth = eval_run.AuthContext(mode="m2m", endpoint_prefix="/internal/evals", headers={})

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(eval_run, "_fetch_eval_conversation_run_context", _boom)
    await eval_run._enrich_result_run_context(AsyncMock(), "http://localhost:8000", auth, result)

    assert result.conversation_run_id == "run_xyz"
    assert result.run_context is None
