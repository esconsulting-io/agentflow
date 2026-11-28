"""The eval replay CLI stops a run after three consecutive instant turn failures, counted across scenarios."""

from __future__ import annotations

from collections.abc import Iterator
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading

import pytest

from scripts.eval import run as eval_run

pytestmark = pytest.mark.integration

SCENARIO_COUNT = 6


class _FailingAgentFlow(ThreadingHTTPServer):
    """An AgentFlow endpoint whose health check passes while every chat turn fails instantly with HTTP 503."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FailingAgentFlowHandler)
        self.chat_requests: list[dict] = []


class _FailingAgentFlowHandler(BaseHTTPRequestHandler):
    server: _FailingAgentFlow

    def _respond(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - http.server handler name
        if self.path == "/health":
            self._respond(200, {"status": "healthy"})
        elif self.path == "/api/v1/agents":
            self._respond(200, {"agents": [{"id": "local-agent", "name": "MainAgent"}]})
        else:
            self._respond(404, {"error": self.path})

    def do_POST(self) -> None:  # noqa: N802 - http.server handler name
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/api/v1/agents/local-agent/chat":
            self._respond(404, {"error": self.path})
            return
        self.server.chat_requests.append(body)
        self._respond(503, {"error": "backend unavailable"})

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - http.server signature
        return


@pytest.fixture
def failing_agentflow() -> Iterator[_FailingAgentFlow]:
    server = _FailingAgentFlow()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("turns_per_scenario", [1, 2])
@pytest.mark.parametrize("concurrency", [1, 2])
async def test_run_aborts_after_three_instant_failures_across_scenarios(
    tmp_path: Path,
    failing_agentflow: _FailingAgentFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    concurrency: int,
    turns_per_scenario: int,
) -> None:
    """Fails when instant failures in separate scenarios do not add up to an abort, or when a failed first turn
    that ends its scenario for lack of a conversation id is not counted before the runner moves on."""
    # Every fixture failure is instant by contract; a loaded machine must not make a 503 count as a slow turn.
    monkeypatch.setattr(eval_run, "_INSTANT_FAILURE_MS", 60_000)
    dataset = tmp_path / "dataset.json"
    dataset.write_text(
        json.dumps(
            [
                {
                    "id": f"scenario_{index}",
                    "source_conversation_id": f"source_{index}",
                    "turns": [
                        {"user_message": f"Look up record {index} part {turn}", "reference_response": "Record"}
                        for turn in range(turns_per_scenario)
                    ],
                }
                for index in range(SCENARIO_COUNT)
            ]
        ),
        encoding="utf-8",
    )
    results = tmp_path / "results.tsv"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "scripts.eval.run",
            "--dataset-file",
            str(dataset),
            "--skip-preflight",
            "--auth-mode",
            "none",
            "--agent-selection",
            "single",
            "--agent-id",
            "local-agent",
            "--base-url",
            f"http://127.0.0.1:{failing_agentflow.server_address[1]}",
            "--concurrency",
            str(concurrency),
            "--output",
            str(results),
        ],
    )

    await eval_run.main()

    output = capsys.readouterr().out
    assert "3 consecutive instant failures" in output
    # Work admitted before the abort may finish its in-flight turn; nothing further is sent.
    assert 3 <= len(failing_agentflow.chat_requests) <= 2 + concurrency, output
    with results.open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    assert len(rows) == len(failing_agentflow.chat_requests)
    assert {row["status"] for row in rows} == {"crash"}
