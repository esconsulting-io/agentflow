#!/usr/bin/env python3
"""Check that the load harness fails when it should and cleans up when interrupted.

A harness that reports a pass it did not earn is worse than none, so these
checks feed it the failures it exists to catch and require a non-zero exit, the
right reason, and a result file that still holds the numbers:

- a chat turn that is cancelled, or answered by something other than the
  stand-in provider, before any load is applied;
- chat turns that start being cancelled under load;
- k6 exiting non-zero, writing no summary, dropping iterations, an empty
  workload, a route failing unexpectedly, a write returning the wrong object;
- a database configuration that resolves anywhere but the disposable database;
- a throwaway-tenant run interrupted mid-load, and one killed outright.

The first group runs against a small stand-in for AgentFlow started here and
needs only k6. The last two groups need the stack ``run_local.sh`` starts and
run when ``--base-url`` and ``--database-url`` are given
(``LOAD_SELF_CHECK=1 benchmarks/load/run_local.sh``).

This is tooling for the harness, not coverage of AgentFlow, so it lives beside
the harness and runs in the load workflow rather than in the pytest suite.
"""

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import psycopg
from sqlalchemy.engine import make_url
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

LOAD_DIR = Path(__file__).resolve().parent
REPO_ROOT = LOAD_DIR.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from benchmarks.load.chat_events import CANCELLED, COMPLETED, WRONG_ANSWER, parse_events, turn_outcome  # noqa: E402
from benchmarks.load.cycles import mismatches  # noqa: E402
from benchmarks.load.run import acceptance_violations, budget_violations  # noqa: E402
from benchmarks.load.stub_provider import DEFAULT_TOKENS, expected_reply  # noqa: E402

AGENT_ID = "agent-1"
FIXTURE_RESPONSES: dict[str, Any] = {
    "/api/v1/agents": [{"id": AGENT_ID, "name": "MainAgent"}],
    "/openapi.json": {"paths": {"/api/v1/agents/{agent_id}/chat": {"post": {}}}},
}


def chat_stream(kind: str) -> str:
    """One streamed turn as AgentFlow emits it, ending the way ``kind`` says."""
    root = {"call_id": "agent_1", "root_call_id": "agent_1", "parent_call_id": None}
    now = "2026-01-01T00:00:00+00:00"
    events: list[dict[str, Any]] = [
        {"type": "stream_accepted", **root, "content": {"conversation_id": "conv_1"}, "timestamp": now},
        {"type": "stream_run_started", **root, "content": {"conversation_run_id": "run_1"}, "timestamp": now},
    ]
    if kind == CANCELLED:
        # A cancelled turn still ends with an `end` event for the root call.
        cancelled = {"cancelled": True, "status": "cancelled", "terminal_outcome": "user_stopped"}
        events += [
            {"type": "run_cancelled", **root, "content": {"status": "cancelled", "terminal": True}},
            {
                "type": "end",
                **root,
                "content": {"result": cancelled},
                "metadata": {"terminal_outcome": "user_stopped", "execution_status": "cancelled"},
                "timestamp": now,
            },
        ]
    else:
        answer = expected_reply(DEFAULT_TOKENS) if kind == COMPLETED else "Hello! How can I help you today?"
        events += [
            {"type": "delta", **root, "content": answer, "metadata": {}, "timestamp": now},
            {"type": "end", **root, "content": {"result": answer, "success": True}, "metadata": {}, "timestamp": now},
        ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


@contextmanager
def serve_stand_in(app: Starlette) -> Iterator[str]:
    """Keep ownership of the listener until the server has shut down, even on failed checks."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Load stand-in did not start")
                time.sleep(0.02)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Load stand-in did not stop")


class StandInAgentFlow:
    """Answers the fixture lookups and serves chat turns whose ending the check chooses."""

    def __init__(self) -> None:
        self.turn_kind: Callable[[int], str] = lambda _turn: COMPLETED
        self.turns = 0
        self.app = Starlette(
            routes=[
                Route(f"/api/v1/agents/{AGENT_ID}/chat", self.chat, methods=["POST"]),
                Route("/{path:path}", self.fixture, methods=["GET"]),
            ]
        )

    async def chat(self, _request: Request) -> Response:
        kind = self.turn_kind(self.turns)
        self.turns += 1
        return Response(chat_stream(kind), media_type="text/event-stream")

    async def fixture(self, request: Request) -> Response:
        path = request.url.path
        if path not in FIXTURE_RESPONSES:
            return JSONResponse({"detail": "not found"}, status_code=404)
        return JSONResponse(FIXTURE_RESPONSES[path])

    def set_turn_kind(self, turn_kind: Callable[[int], str]) -> None:
        self.turn_kind, self.turns = turn_kind, 0


def run_chat_profile(base_url: str, results: Path) -> tuple[int, dict[str, Any]]:
    completed = subprocess.run(
        [
            sys.executable,
            str(LOAD_DIR / "run.py"),
            "run",
            "--profile",
            "chat",
            "--latency-only",
            "--base-url",
            base_url,
            "--results-dir",
            str(results),
            "--profile-turns",
            "2",
            "--rate",
            "5",
            "--duration",
            "4s",
        ],
        capture_output=True,
        text=True,
    )
    written = sorted((results / "chat").glob("*.json"), key=lambda path: path.stat().st_mtime)
    return completed.returncode, json.loads(written[-1].read_text()) if written else {}


def result_fixture(**load: Any) -> dict[str, Any]:
    """A passing chat result, with the given load measurements replaced."""
    return {
        "coverage": {"failing": [], "uncovered": []},
        "stopped_before_load": None,
        "endpoints": {"chat.turn": {"route": "POST /chat", "checks": 20, "checkouts_per_request": 2.0}},
        "load": {
            "k6_exit_code": 0,
            "requests": 20,
            "completed_iterations": 20,
            "error_rate": 0.0,
            "check_rate": 1.0,
            "dropped_iteration_rate": 0.0,
            "chat_completed_rate": 1.0,
            "chat_rejected_rate": 0.0,
            **load,
        },
    }


LIMITS = json.loads((LOAD_DIR / "acceptance.json").read_text())["chat"]


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def expect(self, name: str, condition: bool, detail: Any = "") -> None:
        print(f"{'PASS' if condition else 'FAIL'}  {name}" + (f"\n      {detail}" if not condition else ""))
        self.failed += not condition


def check_classification(checks: Checks) -> None:
    expected = expected_reply(DEFAULT_TOKENS)
    for kind in (COMPLETED, CANCELLED, WRONG_ANSWER):
        outcome = turn_outcome(parse_events(chat_stream(kind)), expected)
        checks.expect(f"a {kind} turn is classified as {kind}", outcome == kind, outcome)
    read_step = {"expect": {"id": "{id}", "title": "Load test cycle {unique}"}}
    variables = {"id": "conv_1", "unique": "u1"}
    checks.expect(
        "a read returning the created object passes",
        mismatches(read_step, {"id": "conv_1", "title": "Load test cycle u1"}, variables) == [],
    )
    checks.expect(
        "a read returning a different object fails",
        len(mismatches(read_step, {"id": "conv_2", "title": "Load test cycle u1"}, variables)) == 1,
    )
    checks.expect(
        "an update that did not apply fails",
        len(mismatches({"expect": {"title": "{unique} updated"}}, {"title": "u1"}, variables)) == 1,
    )


def check_acceptance(checks: Checks) -> None:
    def violations(result: dict[str, Any]) -> list[str]:
        return acceptance_violations(result, LIMITS)

    checks.expect("a clean result is accepted", violations(result_fixture()) == [], violations(result_fixture()))
    rejected = {
        "k6 exiting non-zero": result_fixture(k6_exit_code=99),
        "dropped iterations over the limit": result_fixture(dropped_iteration_rate=0.2),
        "failed checks over the limit": result_fixture(check_rate=0.5),
        "request errors over the limit": result_fixture(error_rate=0.05),
        "incomplete chat turns over the limit": result_fixture(chat_completed_rate=0.9),
        "rejected chat turns over the limit": result_fixture(chat_rejected_rate=0.3),
        "a missing chat completion measurement": result_fixture(chat_completed_rate=None),
        "k6 completing no iterations": result_fixture(completed_iterations=0),
    }
    no_summary = result_fixture()
    no_summary["load"] = {"k6_exit_code": 107}
    rejected["k6 writing no summary"] = no_summary
    empty = result_fixture()
    empty["endpoints"] = {}
    rejected["an empty workload"] = empty
    unexpected = result_fixture()
    unexpected["coverage"]["failing"] = [{"route": "GET /api/v1/agents", "status": 500}]
    rejected["a route failing unexpectedly"] = unexpected
    unloaded = result_fixture()
    unloaded["endpoints"]["chat.turn"]["checks"] = 0
    rejected["an operation never called under load"] = unloaded
    for name, result in rejected.items():
        checks.expect(f"{name} is a violation", len(violations(result)) >= 1)

    known = result_fixture()
    known["coverage"]["failing"] = [{"route": "GET /x", "status": 503}]
    checks.expect(
        "a route failing as declared is accepted",
        acceptance_violations(known, {**LIMITS, "known_failing": {"GET /x": 503}}) == [],
    )
    checks.expect(
        "a declared failure with a different status is a violation",
        len(acceptance_violations(known, {**LIMITS, "known_failing": {"GET /x": 404}})) == 1,
    )
    serial = result_fixture()
    serial["serial_only"] = True
    serial["load"] = None
    checks.expect("a serial-only counting run is not judged under load", violations(serial) == [], violations(serial))
    serial_failing = {**serial, "coverage": {"failing": [{"route": "GET /api/v1/agents", "status": 500}]}}
    checks.expect("a serial-only run still rejects an unexpected failure", len(violations(serial_failing)) == 1)
    serial_empty = {**serial, "endpoints": {}}
    checks.expect("a serial-only run still rejects an empty workload", len(violations(serial_empty)) == 1)
    budget = {"default_max_checkouts": 1, "allowed": {}, "uncovered": []}
    over = result_fixture()
    over["endpoints"]["chat.turn"]["checkouts_per_request"] = 3.0
    checks.expect("an operation over its checkout budget is a violation", len(budget_violations(over, budget)) == 1)
    unlisted = result_fixture()
    unlisted["endpoints"]["chat.turn"]["checkouts_per_request"] = 1.0
    unlisted["coverage"]["uncovered"] = [{"route": "GET /new", "reason": "No seeded fixture for {id}"}]
    checks.expect("a route with no fixture and no entry is a violation", len(budget_violations(unlisted, budget)) == 1)
    concurrent = result_fixture()
    concurrent["endpoints"]["chat.turn"]["checkouts_per_request"] = 1.0
    concurrent["endpoints"]["chat.turn"]["peak_concurrent_leases"] = 3
    capped = {**budget, "max_concurrent": {"chat.turn": 2}}
    over_cap = budget_violations(concurrent, capped)
    checks.expect("a request over its concurrent-lease budget is a violation", len(over_cap) == 1, over_cap)
    checks.expect("an uncapped route's concurrency is not judged", budget_violations(concurrent, budget) == [])


def check_runner_end_to_end(checks: Checks) -> None:
    server = StandInAgentFlow()
    with serve_stand_in(server.app) as base_url, tempfile.TemporaryDirectory() as directory:
        status, result = run_chat_profile(base_url, Path(directory) / "ok")
        checks.expect("a run of completed turns exits 0", status == 0, result.get("acceptance"))

        server.set_turn_kind(lambda _turn: CANCELLED)
        status, result = run_chat_profile(base_url, Path(directory) / "cancelled")
        checks.expect("a cancelled first turn exits 1", status == 1, status)
        checks.expect("a cancelled first turn applies no load", result.get("load") is None, result.get("load"))
        checks.expect("the result is still written", "cancelled" in str(result.get("stopped_before_load")))

        server.set_turn_kind(lambda _turn: WRONG_ANSWER)
        status, result = run_chat_profile(base_url, Path(directory) / "wrong")
        checks.expect("an answer that is not the stand-in's exits 1", status == 1, status)
        checks.expect("and applies no load", server.turns == 1 and result.get("load") is None, server.turns)

        # The serial phase (three turns) succeeds; every turn under load is cancelled.
        server.set_turn_kind(lambda turn: COMPLETED if turn < 3 else CANCELLED)
        status, result = run_chat_profile(base_url, Path(directory) / "under_load")
        load = result.get("load") or {}
        checks.expect("turns cancelled under load exit 1", status == 1, status)
        checks.expect(
            "and are counted as cancelled, not completed",
            load.get("chat_completed_rate") == 0 and load.get("chat_cancelled_rate") == 1,
            load,
        )
        checks.expect("and the measurements are kept", load.get("requests", 0) > 0, load)

    with socket.socket() as probe:
        checks.expect(
            "the chat stand-in no longer accepts connections after the profile checks",
            probe.connect_ex(("127.0.0.1", urlsplit(base_url).port)) == errno.ECONNREFUSED,
        )


def check_destination_isolation(checks: Checks, database_url: str | None) -> None:
    local = make_url(database_url or "postgresql://postgres:postgres@localhost:5432/loadtest")

    database = local.database
    if database is None:
        raise ValueError("the isolation check needs a database URL that names a database")

    def destination(marker: str, **overrides: str) -> subprocess.CompletedProcess:
        pinned = {
            "DATABASE_URL": local.render_as_string(hide_password=False),
            "AURORA_ENDPOINT": local.host,
            "AURORA_PORT": str(local.port),
            "AURORA_USERNAME": local.username,
            "AURORA_PASSWORD": local.password,
            "POSTGRES_HOST": local.host,
            "POSTGRES_PORT": str(local.port),
            "POSTGRES_USER": local.username,
            "POSTGRES_PASSWORD": local.password,
        }
        return subprocess.run(
            [
                sys.executable,
                str(LOAD_DIR / "destination.py"),
                "--tenant",
                database,
                "--port",
                str(local.port),
                "--marker",
                marker,
            ],
            env={**os.environ, **pinned, **overrides},
            capture_output=True,
            text=True,
        )

    elsewhere = destination("unused", AURORA_ENDPOINT="aurora.example.invalid")
    checks.expect(
        "an inherited AURORA_ENDPOINT is refused",
        elsewhere.returncode == 1 and "conflicts with the runtime database endpoint" in elsewhere.stderr,
        elsewhere.stderr,
    )
    provisioning = destination("unused", POSTGRES_HOST="postgres.example.invalid")
    checks.expect(
        "an inherited POSTGRES_HOST is refused",
        provisioning.returncode == 1 and "conflicts with the runtime database endpoint" in provisioning.stderr,
        provisioning.stderr,
    )
    if database_url:
        other = destination("not-this-run")
        checks.expect(
            "a database this run did not start is refused",
            other.returncode == 1 and "not the database this run started" in other.stderr,
            other.stderr,
        )


def check_tenant_lifecycle(checks: Checks, base_url: str, database_url: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        results = Path(directory)
        tenant_py = [sys.executable, str(LOAD_DIR / "tenant.py"), "--results-dir", str(results)]
        run = [
            *tenant_py,
            "run",
            "--base-url",
            base_url,
            "--environment",
            "self-check",
            "--dev-bypass",
            "--teardown",
            "database",
            "--database-url",
            database_url,
            "--profiles",
            "chat",
            "--conversations",
            "5",
            "--drain-seconds",
            "2",
            "--",
            "--duration",
            "120s",
            "--profile-turns",
            "1",
        ]

        def entries() -> list[dict[str, Any]]:
            return [json.loads(path.read_text()) for path in sorted((results / "tenants").glob("*.json"))]

        admin_url = make_url(database_url).set(drivername="postgresql", database="postgres")

        def exists(tenant: str) -> bool:
            with psycopg.connect(admin_url.render_as_string(hide_password=False), autocommit=True) as connection:
                found = connection.execute("SELECT 1 FROM pg_database WHERE datname = %s", (tenant,)).fetchone()
            return found is not None

        def start_and_wait_for_load() -> tuple[subprocess.Popen, str]:
            before = {entry["tenant"] for entry in entries()} if (results / "tenants").exists() else set()
            process = subprocess.Popen(run, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline and process.poll() is None:
                running = [
                    entry for entry in entries() if entry["tenant"] not in before and entry["state"] == "running"
                ]
                if running:
                    # Long enough for the serial turns to finish and k6 to be applying load.
                    time.sleep(15)
                    return process, running[0]["tenant"]
                time.sleep(1)
            raise RuntimeError("the throwaway-tenant run never reached its load phase")

        process, tenant = start_and_wait_for_load()
        checks.expect("the tenant exists while the run is under load", exists(tenant))
        process.send_signal(signal.SIGINT)
        status = process.wait(timeout=180)
        state = next(entry["state"] for entry in entries() if entry["tenant"] == tenant)
        checks.expect("an interrupted run exits non-zero", status == 130, status)
        checks.expect("an interrupted run tears its tenant down", not exists(tenant) and state == "torn_down", state)

        process, tenant = start_and_wait_for_load()
        process.kill()
        process.wait()
        checks.expect("a killed run leaves its tenant behind, recorded in the ledger", exists(tenant))
        first = subprocess.run([*tenant_py, "teardown", "--all"], capture_output=True, text=True)
        checks.expect("teardown --all removes it", first.returncode == 0 and not exists(tenant), first.stdout)
        again = subprocess.run([*tenant_py, "teardown", "--tenant", tenant], capture_output=True, text=True)
        checks.expect("teardown can be repeated", again.returncode == 0, again.stdout + again.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", help="A local dev-bypass AgentFlow, for the tenant lifecycle checks")
    parser.add_argument("--database-url", help="Its disposable database")
    args = parser.parse_args()
    checks = Checks()
    check_classification(checks)
    check_acceptance(checks)
    check_runner_end_to_end(checks)
    from benchmarks.load.campaign_self_check import check_campaign

    check_campaign(checks)
    check_destination_isolation(checks, args.database_url)
    if args.base_url and args.database_url:
        check_tenant_lifecycle(checks, args.base_url, args.database_url)
    else:
        print("SKIP  tenant lifecycle checks (pass --base-url and --database-url)")
    print(f"\n{checks.failed} checks failed" if checks.failed else "\nAll checks passed")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
