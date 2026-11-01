from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from scripts.eval import upload as upload_module

pytestmark = pytest.mark.unit


def test_eval_id_scenario_and_turn_strips_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn(
        "automated_latest_news_nvidia__root_mainagent_t12"
    )

    assert scenario_id == "automated_latest_news_nvidia"
    assert turn_index == 12


def test_eval_id_scenario_and_turn_strips_mixed_case_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier__root_MainAgent_t2")

    assert scenario_id == "customer_tier"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_double_underscores_in_scenario_id() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer__retention_t2")

    assert scenario_id == "customer__retention"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_t_in_scenario_id_with_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier__root_mainagent_t2")

    assert scenario_id == "customer_tier"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_t_in_scenario_id_without_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier_t2")

    assert scenario_id == "customer_tier"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_t_in_single_turn_scenario_id() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier")

    assert scenario_id == "customer_tier"
    assert turn_index == 0


def test_eval_id_scenario_and_turn_strips_root_suffix_without_turn_index() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier__root_mainagent")

    assert scenario_id == "customer_tier"
    assert turn_index == 0


def test_trace_identity_does_not_treat_numeric_root_slug_as_turn_suffix() -> None:
    trace = {
        "scenario_id": "customer_tier__root_t0",
        "turn_index": 2,
        "run_index": 3,
    }

    assert upload_module._trace_upload_identity(trace) == ("customer_tier", 2, 3)
    assert upload_module._trace_upload_identity(trace, preserve_root=True) == (
        "customer_tier__t0",
        2,
        3,
    )


def test_build_run_payload_copies_scenario_snapshots_from_traces(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    trace_path = tmp_path / "results.traces.jsonl"
    eval_id = "scenario_a_t0"

    scored_path.write_text(
        "\n".join(
            [
                "\t".join(
                    [
                        "eval_id",
                        "run_index",
                        "quality",
                        "correctness",
                        "completeness",
                        "tool_selection",
                        "formatting",
                        "safety",
                        "passed",
                        "primary_failure",
                        "latency_ms",
                        "cost_usd",
                        "critique",
                    ]
                ),
                "\t".join([eval_id, "0", "1", "1", "1", "1", "1", "1", "true", "none", "10", "0.01", "ok"]),
            ]
        ),
        encoding="utf-8",
    )
    trace_path.write_text(
        json.dumps(
            {
                "scenario_id": "scenario_a",
                "turn_index": 0,
                "run_index": 0,
                "user_input": "Prompt at run time.",
                "reference_response": "Expected at run time.",
                "reference_tool_calls": ["RecordsAgent"],
                "metrics": {"tokens_in": 8800, "tokens_out": 210},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    payload = upload_module.build_run_payload(
        scored_tsv=str(scored_path),
        run_log=None,
        dataset_id="dataset",
        tag="baseline",
        commit_sha="abc123",
        traces=upload_module.load_trace_jsonl(str(trace_path)),
    )

    score = payload["scores"][0]
    assert score["user_message"] == "Prompt at run time."
    assert score["expected_response"] == "Expected at run time."
    assert json.loads(score["expected_tool_calls"]) == ["RecordsAgent"]
    assert score["tokens_in"] == 8800
    assert score["tokens_out"] == 210


def test_build_run_payload_preserves_turn_index_and_uploads_call_families(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    run_log_path = tmp_path / "results.log"
    eval_id = "automated_latest_news_nvidia__root_mainagent_t1"

    scored_path.write_text(
        "\n".join(
            [
                "\t".join(
                    [
                        "eval_id",
                        "run_index",
                        "quality",
                        "correctness",
                        "completeness",
                        "tool_selection",
                        "tool_f1",
                        "formatting",
                        "safety",
                        "passed",
                        "primary_failure",
                        "latency_ms",
                        "cost_usd",
                        "critique",
                    ]
                ),
                "\t".join(
                    [
                        eval_id,
                        "0",
                        "0.91",
                        "0.9",
                        "0.92",
                        "0.93",
                        "0.875",
                        "0.94",
                        "0.95",
                        "true",
                        "none",
                        "123",
                        "0.004",
                        "Looks correct.",
                    ]
                ),
            ]
        ),
        encoding="utf-8",
    )
    run_log_path.write_text(
        "\n".join(
            [
                f"--- {eval_id}#run0 ---",
                "tools_called: RecordsAgent, search_records, agent.task",
                "direct_tool_calls: search_records",
                "sub_agent_calls: RecordsAgent",
                "task_calls: agent.task",
                "error: transient failure",
                "response: Done",
                "tokens_in: 1234",
                "tokens_out: 56",
                "---",
                "",
            ]
        ),
        encoding="utf-8",
    )

    payload = upload_module.build_run_payload(
        scored_tsv=str(scored_path),
        run_log=str(run_log_path),
        dataset_id="automated_evals",
        tag="baseline",
        commit_sha="abc123",
    )

    score = payload["scores"][0]
    assert score["scenario_id"] == "automated_latest_news_nvidia"
    assert score["turn_index"] == 1
    assert score["run_index"] == 0
    assert json.loads(score["actual_tool_calls"]) == ["RecordsAgent", "search_records", "agent.task"]
    assert json.loads(score["actual_direct_tool_calls"]) == ["search_records"]
    assert json.loads(score["actual_sub_agent_calls"]) == ["RecordsAgent"]
    assert json.loads(score["actual_task_calls"]) == ["agent.task"]
    assert score["actual_response"] == "Done"
    assert score["passed"] is True
    assert score["primary_failure"] == "none"
    assert score["tool_f1"] == pytest.approx(0.875)
    assert score["critique"] == "Looks correct."
    assert score["error"] == "transient failure"
    assert score["tokens_in"] == 1234
    assert score["tokens_out"] == 56
    assert payload["status"] == "running"


def test_build_run_payload_preserves_root_suffixes_when_score_identities_collide(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    columns = [
        "eval_id",
        "run_index",
        "quality",
        "correctness",
        "completeness",
        "tool_selection",
        "formatting",
        "safety",
        "passed",
        "primary_failure",
        "latency_ms",
        "cost_usd",
        "critique",
    ]
    values = ["0", "1", "1", "1", "1", "1", "1", "true", "none", "10", "0.01", "ok"]
    scored_path.write_text(
        "\n".join(
            [
                "\t".join(columns),
                "\t".join(["scenario__root_mainagent_t0", *values]),
                "\t".join(["scenario__root_recordsagent_t0", *values]),
            ]
        ),
        encoding="utf-8",
    )

    payload = upload_module.build_run_payload(
        scored_tsv=str(scored_path),
        run_log=None,
        dataset_id="dataset",
        tag="multi-root",
        commit_sha="abc123",
    )

    assert [score["scenario_id"] for score in payload["scores"]] == [
        "scenario__mainagent",
        "scenario__recordsagent",
    ]


def test_build_run_payload_shortens_colliding_root_scenario_ids(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    long_eval = "misdirect_wiki_crm_contradiction_renewal_01__root_modelcouncilagent_t0"
    columns = [
        "eval_id",
        "run_index",
        "quality",
        "correctness",
        "completeness",
        "tool_selection",
        "formatting",
        "safety",
        "passed",
        "primary_failure",
        "latency_ms",
        "cost_usd",
        "critique",
    ]
    values = ["0", "1", "1", "1", "1", "1", "1", "true", "none", "10", "0.01", "ok"]
    scored_path.write_text(
        "\n".join(
            [
                "\t".join(columns),
                "\t".join([long_eval.replace("modelcouncilagent", "mainagent"), *values]),
                "\t".join([long_eval, *values]),
            ]
        ),
        encoding="utf-8",
    )

    payload = upload_module.build_run_payload(
        scored_tsv=str(scored_path),
        run_log=None,
        dataset_id="misdirection_15",
        tag="multi-root",
        commit_sha="abc123",
    )

    scenario_ids = [score["scenario_id"] for score in payload["scores"]]
    assert all(len(scenario_id) <= 64 for scenario_id in scenario_ids)
    assert scenario_ids == [
        "misdirect_wiki_crm_contradiction_renewal_01__mainagent",
        "misdirect_wiki_crm_contradiction_renewal_01__modelcouncilagent",
    ]


class _Response:
    def __init__(self, status_code: int, body: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._body = body or {}
        self.text = text

    def json(self) -> dict:
        return self._body


def test_upload_run_redacts_full_traces_and_finalizes_in_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict]] = []
    long_prompt = "p" * 8_000
    traces = [
        {
            "scenario_id": "scenario__root_mainagent",
            "turn_index": 2,
            "run_index": 3,
            "events": [{"type": "trace", "content": {"api_key": "secret", "prompt": long_prompt}}],
        }
    ]

    def post(url: str, **kwargs) -> _Response:
        calls.append(("POST", url, kwargs))
        return _Response(201, {"id": "dashboard-run"})

    def put(url: str, **kwargs) -> _Response:
        calls.append(("PUT", url, kwargs))
        return _Response(201)

    def patch(url: str, **kwargs) -> _Response:
        calls.append(("PATCH", url, kwargs))
        return _Response(200)

    monkeypatch.setattr(upload_module.httpx, "post", post)
    monkeypatch.setattr(upload_module.httpx, "put", put)
    monkeypatch.setattr(upload_module.httpx, "patch", patch)

    result = upload_module.upload_run(
        {
            "id": "local-run",
            "dataset_id": "dataset",
            "tag": "test",
            "status": "running",
            "scores": [],
        },
        api_base="https://dashboard.example/api",
        traces=traces,
    )

    assert result == {"id": "dashboard-run"}
    assert [call[0] for call in calls] == ["POST", "PUT", "PATCH"]
    assert calls[1][1] == "https://dashboard.example/api/runs/dashboard-run/traces/scenario/2/3"
    uploaded_trace = json.loads(calls[1][2]["content"])
    assert uploaded_trace["events"][0]["content"]["api_key"] == "[REDACTED]"
    assert uploaded_trace["events"][0]["content"]["prompt"] == long_prompt
    assert calls[2][1] == "https://dashboard.example/api/runs"
    assert calls[2][2]["params"] == {"id": "dashboard-run"}
    assert calls[2][2]["json"] == {"status": "completed"}


def test_upload_run_preserves_root_suffixes_when_trace_identities_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    put_urls: list[str] = []
    monkeypatch.setattr(upload_module.httpx, "post", lambda *_args, **_kwargs: _Response(201, {"id": "run-1"}))
    monkeypatch.setattr(
        upload_module.httpx,
        "put",
        lambda url, **_kwargs: put_urls.append(url) or _Response(201),
    )
    monkeypatch.setattr(upload_module.httpx, "patch", lambda *_args, **_kwargs: _Response(200))

    result = upload_module.upload_run(
        {"dataset_id": "dataset", "tag": "test", "status": "running", "scores": []},
        traces=[
            {"scenario_id": "scenario__root_mainagent", "turn_index": 0, "run_index": 0, "events": []},
            {"scenario_id": "scenario__root_recordsagent", "turn_index": 0, "run_index": 0, "events": []},
        ],
        api_base="https://dashboard.example/api",
    )

    assert result == {"id": "run-1"}
    assert put_urls == [
        "https://dashboard.example/api/runs/run-1/traces/scenario__mainagent/0/0",
        "https://dashboard.example/api/runs/run-1/traces/scenario__recordsagent/0/0",
    ]


@pytest.mark.parametrize("status", ["running", "completed"])
def test_upload_run_rejects_response_without_confirmed_run_id(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    monkeypatch.setattr(upload_module.httpx, "post", lambda *_args, **_kwargs: _Response(201, {}))

    result = upload_module.upload_run(
        {
            "id": "client-generated-run",
            "dataset_id": "dataset",
            "tag": "test",
            "status": status,
            "scores": [],
        },
        api_base="https://dashboard.example/api",
    )

    assert result is None


def test_full_trace_redaction_does_not_silently_truncate_oversize_strings() -> None:
    prompt = "p" * (upload_module.MAX_TRACE_BODY_BYTES + 1)

    redacted = upload_module._redact_full_trace({"events": [{"content": {"prompt": prompt, "api_key": "secret"}}]})

    assert redacted["events"][0]["content"]["prompt"] == prompt
    assert redacted["events"][0]["content"]["api_key"] == "[REDACTED]"


def test_compact_trace_for_upload_drops_delta_events() -> None:
    compacted = upload_module._compact_trace_for_upload(
        {
            "scenario_id": "one",
            "final_response": "done",
            "events": [
                {"type": "start", "content": {"name": "tool"}},
                {"type": "delta", "content": "Hel"},
                {"type": "delta", "content": "lo"},
                {"type": "end", "content": {"result": "ok"}},
            ],
        }
    )

    assert [event["type"] for event in compacted["events"]] == ["start", "end"]
    assert compacted["final_response"] == "done"
    assert compacted["trace_compacted"]["dropped_delta_events"] == 2
    assert compacted["trace_compacted"]["reason"] == "size_limit"


def test_compact_trace_for_upload_leaves_traces_without_deltas_unchanged() -> None:
    trace = {
        "scenario_id": "one",
        "events": [{"type": "start", "content": {"name": "tool"}}],
    }

    assert upload_module._compact_trace_for_upload(trace) is trace


def test_upload_run_compacts_oversized_delta_trace_and_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminal_statuses: list[str] = []
    uploaded: list[dict] = []
    monkeypatch.setattr(upload_module, "MAX_TRACE_BODY_BYTES", 400)
    monkeypatch.setattr(
        upload_module,
        "_maybe_gzip_trace_body",
        lambda body, **_kwargs: (body, {}),
    )
    monkeypatch.setattr(upload_module.httpx, "post", lambda *_args, **_kwargs: _Response(201, {"id": "run-1"}))
    monkeypatch.setattr(
        upload_module.httpx,
        "put",
        lambda _url, **kwargs: uploaded.append(json.loads(kwargs["content"])) or _Response(201),
    )
    monkeypatch.setattr(
        upload_module.httpx,
        "patch",
        lambda *_args, **kwargs: terminal_statuses.append(kwargs["json"]["status"]) or _Response(200),
    )

    result = upload_module.upload_run(
        {"dataset_id": "dataset", "tag": "test", "status": "running", "scores": []},
        traces=[
            {
                "scenario_id": "oversized-deltas",
                "turn_index": 0,
                "run_index": 0,
                "final_response": "ok",
                "events": [
                    {"type": "start", "content": {"name": "tool"}},
                    *[{"type": "delta", "content": "x" * 80} for _ in range(20)],
                    {"type": "end", "content": {"result": "ok"}},
                ],
            }
        ],
        api_base="https://dashboard.example/api",
    )

    assert result == {"id": "run-1"}
    assert terminal_statuses == ["completed"]
    assert len(uploaded) == 1
    body = uploaded[0]
    assert [event["type"] for event in body["events"]] == ["start", "end"]
    assert body["trace_compacted"]["dropped_delta_events"] == 20
    assert body["trace_compacted"]["original_byte_size"] > 400
    assert body["final_response"] == "ok"


def test_upload_run_uploads_truncated_trace_when_over_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    terminal_statuses: list[str] = []
    marker_uploads: list[dict] = []
    monkeypatch.setattr(upload_module, "MAX_TRACE_BODY_BYTES", 10)
    monkeypatch.setattr(upload_module.httpx, "post", lambda *_args, **_kwargs: _Response(201, {"id": "run-1"}))
    monkeypatch.setattr(
        upload_module.httpx,
        "put",
        lambda _url, **kwargs: marker_uploads.append(json.loads(kwargs["content"])) or _Response(201),
    )
    monkeypatch.setattr(
        upload_module.httpx,
        "patch",
        lambda *_args, **kwargs: terminal_statuses.append(kwargs["json"]["status"]) or _Response(200),
    )

    result = upload_module.upload_run(
        {"dataset_id": "dataset", "tag": "test", "status": "running", "scores": []},
        traces=[
            {
                "scenario_id": "oversized",
                "turn_index": 2,
                "run_index": 3,
                "events": [{"content": "too large"}],
            }
        ],
        api_base="https://dashboard.example/api",
    )

    assert result == {"id": "run-1"}
    assert terminal_statuses == ["completed"]
    assert len(marker_uploads) == 1
    marker = marker_uploads[0]
    assert marker["scenario_id"] == "oversized"
    assert marker["turn_index"] == 2
    assert marker["run_index"] == 3
    assert marker["status"] == "truncated"
    assert marker["events"] == []
    assert marker["trace_omitted"]["reason"] == "size_limit"
    assert marker["trace_omitted"]["original_byte_size"] > 10
    assert marker["trace_omitted"]["max_byte_size"] == 10


def test_prepare_trace_for_upload_preserves_partial_content_with_string_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        upload_module,
        "_maybe_gzip_trace_body",
        lambda body, **_kwargs: (body, {}),
    )
    prompt = "p" * 500
    trace = {
        "scenario_id": "scenario",
        "turn_index": 0,
        "run_index": 0,
        "events": [{"content": {"prompt": prompt, "api_key": "secret"}}],
    }
    _, body, headers, truncation_meta = upload_module._prepare_trace_for_upload(
        trace,
        scenario_id="scenario",
        turn_index=0,
        run_index=0,
        max_bytes=560,
    )

    uploaded = json.loads(body.decode("utf-8"))
    assert truncation_meta is not None
    assert len(body) <= 560
    assert uploaded["events"]
    assert uploaded["events"][0]["content"]["api_key"] == "[REDACTED]"
    assert "...<truncated" in uploaded["events"][0]["content"]["prompt"]


def test_prepare_trace_for_upload_uses_gzip_when_it_fits_under_limit() -> None:
    trace = {
        "scenario_id": "scenario",
        "turn_index": 0,
        "run_index": 0,
        "events": [{"content": {"prompt": "x" * 20_000}}],
    }
    _, body, headers, truncation_meta = upload_module._prepare_trace_for_upload(
        trace,
        scenario_id="scenario",
        turn_index=0,
        run_index=0,
        max_bytes=2_000,
    )

    assert truncation_meta is None
    assert headers == {"Content-Encoding": "gzip"}
    assert len(body) <= 2_000
    assert json.loads(gzip.decompress(body).decode("utf-8"))["events"][0]["content"]["prompt"] == "x" * 20_000


def test_prepare_trace_for_upload_truncates_when_gzip_fits_but_json_exceeds_limit() -> None:
    """Dashboard rejects decompressed JSON over 25MB even if gzip is under 10MB."""
    prompt = "x" * 50_000
    trace = {
        "scenario_id": "core_meetings_search_01",
        "turn_index": 0,
        "run_index": 0,
        "events": [{"type": "end", "content": {"result": prompt}}],
    }

    prepared, body, headers, truncation_meta = upload_module._prepare_trace_for_upload(
        trace,
        scenario_id="core_meetings_search_01",
        turn_index=0,
        run_index=0,
        max_bytes=10_000,
        max_json_bytes=8_000,
    )

    decoded = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
    uploaded = json.loads(decoded.decode("utf-8"))

    assert truncation_meta is not None
    assert len(decoded) <= 8_000
    assert len(body) <= 10_000
    assert "...<truncated" in uploaded["events"][0]["content"]["result"]
    assert prepared["trace_truncated"]["max_byte_size"] == 10_000


def test_upload_run_leaves_complete_data_running_when_finalization_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict]] = []

    def post(url: str, **kwargs) -> _Response:
        calls.append(("POST", url, kwargs))
        return _Response(201, {"id": "run-1"})

    def put(url: str, **kwargs) -> _Response:
        calls.append(("PUT", url, kwargs))
        return _Response(201)

    def patch(url: str, **kwargs) -> _Response:
        calls.append(("PATCH", url, kwargs))
        return _Response(503, text="temporarily unavailable")

    monkeypatch.setattr(upload_module.httpx, "post", post)
    monkeypatch.setattr(upload_module.httpx, "put", put)
    monkeypatch.setattr(upload_module.httpx, "patch", patch)

    result = upload_module.upload_run(
        {"dataset_id": "dataset", "tag": "test", "status": "running", "scores": []},
        traces=[{"scenario_id": "one", "turn_index": 0, "run_index": 0, "events": []}],
        api_base="https://dashboard.example/api",
    )

    assert result is None
    assert [call[0] for call in calls] == ["POST", "PUT", "PATCH"]
    assert calls[-1][2]["json"] == {"status": "completed"}


def test_upload_run_retries_failures_and_continues_remaining_traces(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict]] = []

    def post(url: str, **kwargs) -> _Response:
        calls.append(("POST", url, kwargs))
        return _Response(201, {"id": "run-1"})

    def put(url: str, **kwargs) -> _Response:
        calls.append(("PUT", url, kwargs))
        if "/traces/two/" in url:
            return _Response(500, text="storage unavailable")
        return _Response(201)

    def patch(url: str, **kwargs) -> _Response:
        calls.append(("PATCH", url, kwargs))
        return _Response(200)

    monkeypatch.setattr(upload_module.httpx, "post", post)
    monkeypatch.setattr(upload_module.httpx, "put", put)
    monkeypatch.setattr(upload_module.httpx, "patch", patch)
    monkeypatch.setattr(upload_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(upload_module.TraceUploadBatchError) as exc_info:
        upload_module.upload_run(
            {"dataset_id": "dataset", "tag": "test", "status": "running", "scores": []},
            traces=[
                {"scenario_id": "one", "turn_index": 0, "run_index": 0, "events": []},
                {"scenario_id": "two", "turn_index": 0, "run_index": 0, "events": []},
                {"scenario_id": "three", "turn_index": 0, "run_index": 0, "events": []},
            ],
            api_base="https://dashboard.example/api",
        )

    assert exc_info.value.failures[0].identity == "two t0 r0"
    assert "HTTP 500" in exc_info.value.failures[0].reason
    assert [call[0] for call in calls] == ["POST", "PUT", "PUT", "PUT", "PUT", "PUT", "PATCH"]
    assert "/traces/three/0/0" in calls[-2][1]
    assert calls[-1][2]["params"] == {"id": "run-1"}
    assert calls[-1][2]["json"] == {"status": "completed"}


def test_trace_sidecar_discovery_does_not_require_run_log(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored_baseline.tsv"
    trace_path = tmp_path / "results_baseline.traces.jsonl"
    scored_path.write_text("scores", encoding="utf-8")
    trace_path.write_text('{"scenario_id":"one"}\n', encoding="utf-8")

    run_log, trace_jsonl = upload_module._discover_run_log_and_trace(
        str(scored_path),
        run_log=None,
        trace_jsonl=None,
    )

    assert run_log is None
    assert trace_jsonl == str(trace_path)


def test_load_trace_jsonl_rejects_malformed_lines(tmp_path: Path) -> None:
    trace_path = tmp_path / "results.traces.jsonl"
    trace_path.write_text('{"scenario_id":"ok"}\nnot-json\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"results\.traces\.jsonl:2"):
        upload_module.load_trace_jsonl(str(trace_path))


def test_build_run_payload_includes_judge_model_and_replay_id(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    scored_path.write_text(
        "\n".join(
            [
                "\t".join(
                    [
                        "eval_id",
                        "run_index",
                        "quality",
                        "correctness",
                        "completeness",
                        "tool_selection",
                        "formatting",
                        "safety",
                        "passed",
                        "primary_failure",
                        "latency_ms",
                        "cost_usd",
                        "critique",
                    ]
                ),
                "\t".join(["scenario_a_t0", "0", "1", "1", "1", "1", "1", "1", "true", "none", "10", "0.01", "ok"]),
            ]
        ),
        encoding="utf-8",
    )

    payload = upload_module.build_run_payload(
        scored_tsv=str(scored_path),
        run_log=None,
        dataset_id="core_100",
        tag="dashboard_tag_gpt_5_4",
        commit_sha="abc123",
        judge_model="openai/gpt-5.4",
        replay_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )

    assert payload["judge_model"] == "openai/gpt-5.4"
    assert payload["replay_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
