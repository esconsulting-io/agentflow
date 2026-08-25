"""Unit tests for the eval failure report pipeline."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from scripts.eval.failure_report.dashboard import (
    _prefer_model_result,
    parse_run_identifiers,
    resolve_runs_by_id_or_tag,
)
from scripts.eval.failure_report.models import ModelResult, TraceSummary
from scripts.eval.failure_report.summarizer import _extract_json
from scripts.eval.failure_report.trace_reader import TraceReader


def _model_result(*, model: str = "test/model", passed: bool, trace_available: bool = False) -> ModelResult:
    return ModelResult(
        model=model,
        run_id="run_1",
        passed=passed,
        primary_failure="" if passed else "wrong_tool",
        reasoning="",
        actual_tool_calls=[],
        actual_response="",
        trace=TraceSummary(trace_available=trace_available),
    )


def test_extract_json_handles_malformed_content() -> None:
    assert _extract_json("not json") == {}


def test_extract_json_strips_code_fence() -> None:
    parsed = _extract_json('```json\n{"issue_summary": "broken tool call"}\n```')
    assert parsed["issue_summary"] == "broken tool call"


def test_prefer_model_result_prefers_passing() -> None:
    failing = _model_result(passed=False, trace_available=True)
    passing = _model_result(passed=True)
    assert _prefer_model_result(failing, passing) is passing
    assert _prefer_model_result(passing, failing) is passing


def test_prefer_model_result_prefers_trace_on_same_pass_status() -> None:
    without_trace = _model_result(passed=False)
    with_trace = _model_result(passed=False, trace_available=True)
    assert _prefer_model_result(without_trace, with_trace) is with_trace


def test_prefer_model_result_latest_wins_on_tie() -> None:
    first = _model_result(passed=False)
    second = _model_result(passed=False)
    assert _prefer_model_result(first, second) is second


def test_parse_run_identifiers_dedupes_and_splits_commas() -> None:
    assert parse_run_identifiers(
        [
            "dashboard_one, dashboard_two",
            "dashboard_two",
            " run_abc ",
        ]
    ) == ["dashboard_one", "dashboard_two", "run_abc"]


def _runs_db(tmp_path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(tmp_path / "runs.sqlite")
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            dataset_id TEXT,
            tag TEXT,
            model TEXT,
            status TEXT,
            created_at TEXT
        );
        CREATE TABLE scores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT
        );
        INSERT INTO runs VALUES
            ('run_low', 'core_100', 'dashboard_gpt_5_5_low', 'openai/gpt-5.5@low', 'completed', '2026-08-24'),
            ('run_high', 'core_100', 'dashboard_gpt_5_5_high', 'openai/gpt-5.5@high', 'completed', '2026-08-24'),
            ('run_other', 'core_100', 'dashboard_other', 'openai/gpt-5.4@low', 'completed', '2026-08-24');
        INSERT INTO scores (run_id) VALUES ('run_low'), ('run_high'), ('run_other');
        """
    )
    return db


def test_resolve_runs_by_id_or_tag(tmp_path: Path) -> None:
    db = _runs_db(tmp_path)
    resolved = resolve_runs_by_id_or_tag(
        db,
        "core_100",
        ["dashboard_gpt_5_5_low", "run_high"],
    )
    assert set(resolved) == {"openai/gpt-5.5@low", "openai/gpt-5.5@high"}
    assert resolved["openai/gpt-5.5@low"]["id"] == "run_low"
    assert resolved["openai/gpt-5.5@high"]["tag"] == "dashboard_gpt_5_5_high"
    db.close()


def test_resolve_runs_by_id_or_tag_missing(tmp_path: Path) -> None:
    db = _runs_db(tmp_path)
    with pytest.raises(RuntimeError, match="missing_run"):
        resolve_runs_by_id_or_tag(db, "core_100", ["missing_run"])
    db.close()


@pytest.fixture
def trace_fixture(tmp_path: Path) -> tuple[TraceReader, str]:
    blobs_dir = tmp_path / "blobs"
    blobs_dir.mkdir()
    r2_db = tmp_path / "r2.sqlite"
    blob_id = "abc123"
    r2_key = "runs/run_test/scenario/0/0/trace.json"

    trace = {
        "events": [
            {
                "type": "start",
                "call_id": "agent_root",
                "content": {"name": "MainAgent", "role": "agent"},
                "metadata": {"call_type": "agent"},
            },
            {
                "type": "start",
                "call_id": "sub1",
                "content": {"name": "RecordsAgent", "role": "sub_agent"},
                "metadata": {"call_type": "sub_agent"},
            },
            {
                "type": "start",
                "call_id": "tool1",
                "content": {"name": "search_records", "role": "tool"},
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "agent_root",
                "content": {"result": "Found Acme Corp account."},
                "metadata": {"call_type": "agent"},
            },
        ]
    }
    payload = json.dumps(trace).encode("utf-8")
    (blobs_dir / blob_id).write_bytes(payload)

    conn = sqlite3.connect(r2_db)
    conn.execute("CREATE TABLE _mf_objects (key TEXT PRIMARY KEY, blob_id TEXT, size INTEGER)")
    conn.execute(
        "INSERT INTO _mf_objects (key, blob_id, size) VALUES (?, ?, ?)",
        (r2_key, blob_id, len(payload)),
    )
    conn.commit()
    conn.close()

    reader = TraceReader(r2_db, blobs_dir)
    return reader, r2_key


def test_trace_reader_summarize(trace_fixture: tuple[TraceReader, str]) -> None:
    reader, r2_key = trace_fixture
    summary = reader.summarize(r2_key)
    assert summary.trace_available is True
    assert summary.sub_agents == ["RecordsAgent"]
    assert summary.tools == ["search_records"]
    assert "Acme Corp" in summary.final_response
    reader.close()


def test_trace_reader_parse_prefixed_blob() -> None:
    payload = b"PREFIX" + json.dumps({"events": []}).encode("utf-8")
    parsed = TraceReader._parse_blob_json(payload, object_size=len(payload) - len(b"PREFIX"))
    assert parsed == {"events": []}


def test_trace_reader_missing_blob(tmp_path: Path) -> None:
    r2_db = tmp_path / "r2.sqlite"
    conn = sqlite3.connect(r2_db)
    conn.execute("CREATE TABLE _mf_objects (key TEXT PRIMARY KEY, blob_id TEXT, size INTEGER)")
    conn.commit()
    conn.close()

    reader = TraceReader(r2_db, tmp_path / "blobs")
    summary = reader.summarize("missing/key.json")
    assert summary.trace_available is False
    reader.close()
