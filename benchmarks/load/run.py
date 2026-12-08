#!/usr/bin/env python3
"""Run a load profile against a running AgentFlow and write one result file per commit.

Profiles:

- ``read_path``: every GET operation in the server's OpenAPI document that can
  be resolved against the seeded tenant (see ``routes.py``).
- ``write_path``: the create/read/update/delete cycles in ``cycles.json``.
- ``chat``: streamed chat turns. ``--inference mocked`` (the default) requires the
  stand-in provider in ``stub_provider.py`` and stops before applying load when
  the first turn does not return its exact reply. ``--inference real`` spends
  provider budget and needs ``--allow-real-inference``.

Each profile takes two measurements:

1. Database work per request. Requests are sent serially while
   ``pg_stat_statements`` counts queries and a local DogStatsD listener counts
   the pool checkouts the application reports. These numbers are deterministic,
   so they are the ones to gate on.
2. Behaviour under load. k6 drives a fixed arrival rate, or ``--stages`` of
   ramp/hold/ramp-down, across the same requests.

The result file is always written. The run then exits 1 when it breaks a limit
in ``acceptance.json`` (failed checks, errors, rejected or incomplete chat
turns, dropped iterations, an unexpected failing route, a missing measurement,
an empty workload, or k6 itself failing) or, with ``--enforce-budget``, the
checkout budget. Latency is reported, not gated.

Server requirements: ``WORKER_MODE=web`` (worker loops share the tenant
database), and for checkout counts ``DB_TENANT_REGISTRY_ENABLED=true``,
``DD_TRACE_ENABLED=true``, ``DD_AGENT_HOST=127.0.0.1`` and
``DD_DOGSTATSD_PORT`` matching ``--statsd-port``.
"""

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, NamedTuple
import uuid

import asyncpg
from dotenv import load_dotenv
import httpx

LOAD_DIR = Path(__file__).resolve().parent
REPO_ROOT = LOAD_DIR.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from benchmarks.load.chat_events import COMPLETED, parse_events, turn_outcome  # noqa: E402
from benchmarks.load.cycles import (  # noqa: E402
    extract,
    load_cycles,
    mismatches,
    overlay_file,
    render,
    step_id,
    step_route,
    write_coverage,
)
from benchmarks.load.infrastructure import InfrastructureWatch  # noqa: E402
from benchmarks.load.routes import discover_agent_id, discover_fixtures, plan_routes  # noqa: E402
from benchmarks.load.stub_provider import (  # noqa: E402
    DEFAULT_FIRST_TOKEN_MS,
    DEFAULT_TOKEN_INTERVAL_MS,
    DEFAULT_TOKENS,
    expected_reply,
)

DEFAULT_RESULTS_DIR = REPO_ROOT / "tests" / "results" / "load"
READ_PATH = "read_path"
WRITE_PATH = "write_path"
CHAT = "chat"
CHAT_TURN = "chat.turn"
DEFAULT_RATE = {READ_PATH: 20, WRITE_PATH: 2, CHAT: 2}
DEFAULT_MAX_VUS = {READ_PATH: 50, WRITE_PATH: 50, CHAT: 200}
INFERENCE_NONE, INFERENCE_MOCKED, INFERENCE_REAL = "none", "mocked", "real"
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
DURATION_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
MEASURED_KIND = {READ_PATH: "GET routes", WRITE_PATH: "write operations", CHAT: "chat routes"}
# Billing and other end-of-turn writes continue briefly after the stream closes.
CHAT_SETTLE_SECONDS = 1.0

RESET_SQL = "SELECT pg_stat_statements_reset(0, (SELECT oid FROM pg_database WHERE datname = current_database()), 0)"
STATEMENTS_SQL = """
    SELECT query, calls FROM pg_stat_statements
    WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND query NOT ILIKE '%pg_stat_statements%'
"""
NOT_A_QUERY = re.compile(
    r"^\s*(BEGIN|START TRANSACTION|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|SET|SHOW|RESET|DISCARD|DEALLOCATE)\b",
    re.IGNORECASE,
)
CHECKOUT_METRIC = "agentflow.database.pool.checkout"
HOLD_METRIC = "agentflow.database.pool.connection_hold_seconds"
# CONN-1 (roadmap C22): the most tenant sessions one request held at once, and who opened each lease.
PEAK_LEASES_METRIC = "agentflow.database.request.peak_leases"
LEASE_METRIC = "agentflow.database.lease.acquired"
IDLE_SAMPLE_SECONDS = 3
STATSD_SETTLE_SECONDS = 0.1
DATADOG_GAUGE = 3
DATADOG_METRICS = (
    "checkouts_per_request",
    "queries_per_request",
    "connection_hold_ms_per_request",
    "serial_p50_ms",
    "p50_ms",
    "p95_ms",
    "error_rate",
    "check_rate",
)


class StatsdListener(asyncio.DatagramProtocol):
    """Receive the application's DogStatsD packets in place of a Datadog agent."""

    def __init__(self) -> None:
        self.checkouts = 0.0
        self.hold_seconds = 0.0
        self.peak_leases = 0.0
        self.leases_by_subsystem: Counter[str] = Counter()

    def datagram_received(self, data: bytes, _addr: Any) -> None:
        for line in data.decode(errors="replace").splitlines():
            name, _, rest = line.partition(":")
            fields = rest.split("|")
            value = fields[0]
            if name == CHECKOUT_METRIC:
                self.checkouts += float(value)
            elif name == HOLD_METRIC:
                self.hold_seconds += float(value)
            elif name == PEAK_LEASES_METRIC:
                self.peak_leases = max(self.peak_leases, float(value))
            elif name == LEASE_METRIC:
                tags = next((field[1:].split(",") for field in fields[1:] if field.startswith("#")), [])
                subsystem = next((tag.split(":", 1)[1] for tag in tags if tag.startswith("subsystem:")), "unknown")
                self.leases_by_subsystem[subsystem] += int(float(value))

    async def take(self) -> tuple[float, float, float, Counter[str]]:
        await asyncio.sleep(STATSD_SETTLE_SECONDS)
        taken = (self.checkouts, self.hold_seconds, self.peak_leases, self.leases_by_subsystem)
        self.checkouts = self.hold_seconds = self.peak_leases = 0.0
        self.leases_by_subsystem = Counter()
        return taken


class Work(NamedTuple):
    queries: int
    checkouts: float
    hold_seconds: float
    peak_leases: float
    leases_by_subsystem: Counter[str]


class DatabaseProbe:
    """Counts the database work the server does between ``start`` and ``stop``.

    Against a deployed environment there is no database or metrics access, so
    the probe is disabled and every count is reported as ``None``.
    """

    def __init__(self, connection: asyncpg.Connection | None, transport: Any, statsd: StatsdListener | None) -> None:
        self._connection = connection
        self._transport = transport
        self._statsd = statsd

    @classmethod
    async def open(cls, args: argparse.Namespace) -> "DatabaseProbe":
        if args.latency_only:
            return cls(None, None, None)
        database_url = re.sub(r"^postgresql\+\w+://", "postgresql://", args.database_url)
        connection = await asyncpg.connect(database_url)
        try:
            transport, statsd = await asyncio.get_running_loop().create_datagram_endpoint(
                StatsdListener, local_addr=("127.0.0.1", args.statsd_port)
            )
        except BaseException:
            await connection.close()
            raise
        return cls(connection, transport, statsd)

    async def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
        if self._connection is not None:
            await self._connection.close()

    async def _queries(self) -> int:
        assert self._connection is not None
        rows = await self._connection.fetch(STATEMENTS_SQL)
        return sum(row["calls"] for row in rows if not NOT_A_QUERY.match(row["query"]))

    async def idle_queries_per_second(self) -> float | None:
        if self._connection is None:
            return None
        await self._connection.execute(RESET_SQL)
        await asyncio.sleep(IDLE_SAMPLE_SECONDS)
        return round(await self._queries() / IDLE_SAMPLE_SECONDS, 2)

    async def start(self) -> None:
        if self._connection is not None and self._statsd is not None:
            await self._connection.execute(RESET_SQL)
            await self._statsd.take()

    async def stop(self) -> Work | None:
        """Return the database work the server did since ``start``."""
        if self._connection is None or self._statsd is None:
            return None
        checkouts, hold_seconds, peak_leases, by_subsystem = await self._statsd.take()
        return Work(await self._queries(), checkouts, hold_seconds, peak_leases, by_subsystem)


@dataclass
class Sample:
    """Serial measurements for one route or cycle step."""

    route: str
    requests: int = 0
    queries: int = 0
    checkouts: float = 0.0
    hold_seconds: float = 0.0
    peak_leases: float = 0.0
    leases_by_subsystem: Counter[str] = field(default_factory=Counter)
    counted: bool = True
    durations: list[float] | None = None

    def add(self, work: Work | None, requests: int, durations: list[float]) -> None:
        self.requests += requests
        self.durations = [*(self.durations or []), *durations]
        if work is None:
            self.counted = False
            return
        self.queries += work.queries
        self.checkouts += work.checkouts
        self.hold_seconds += work.hold_seconds
        self.peak_leases = max(self.peak_leases, work.peak_leases)
        self.leases_by_subsystem.update(work.leases_by_subsystem)

    def values(self) -> dict[str, Any]:
        counted = self.counted and self.requests > 0
        return {
            "route": self.route,
            "queries_per_request": round(self.queries / self.requests, 2) if counted else None,
            "checkouts_per_request": round(self.checkouts / self.requests, 2) if counted else None,
            "connection_hold_ms_per_request": round(self.hold_seconds * 1000 / self.requests, 2) if counted else None,
            "serial_p50_ms": round(statistics.median(self.durations), 1) if self.durations else None,
            "peak_concurrent_leases": int(self.peak_leases) if counted else None,
            "leases_per_request_by_subsystem": (
                {
                    name: round(count / self.requests, 2)
                    for name, count in sorted(self.leases_by_subsystem.items(), key=lambda item: (-item[1], item[0]))
                }
                if counted
                else None
            ),
        }


@dataclass
class Profiled:
    """What the serial phase produced and what the k6 phase should replay."""

    coverage: dict[str, Any]
    endpoints: dict[str, dict[str, Any]]
    k6_script: str
    k6_plan_variable: str
    k6_plan: Any
    k6_iterations: int
    k6_duration: str | None = None
    k6_extra_metrics: tuple[str, ...] = ()
    # Set when the serial phase shows that applying load would be wrong, not merely unsuccessful.
    stop_before_load: str | None = None


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.strip()


def request_headers(args: argparse.Namespace) -> dict[str, str]:
    headers = {}
    if os.getenv("AUTH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['AUTH_TOKEN']}"
    if args.tenant:
        headers["x-agentflow-tenant"] = args.tenant
    if args.user_id:
        headers["x-agentflow-user-id"] = args.user_id
    return headers


def auth_mode(args: argparse.Namespace) -> str:
    if os.getenv("AUTH_TOKEN"):
        return "bearer"
    return "dev-bypass" if args.tenant or args.user_id else "server-default"


def duration_seconds(duration: str) -> float:
    parts = DURATION_PART.findall(duration)
    if not parts or "".join(number + unit for number, unit in parts) != duration:
        raise SystemExit(f"Cannot read duration {duration!r}; use forms like 30s, 5m or 1m30s")
    return sum(float(number) * DURATION_SECONDS[unit] for number, unit in parts)


def parse_stages(value: str) -> list[dict[str, Any]]:
    """``10:2m,10:10m,0:2m`` ramps to 10/s over 2m, holds 10/s for 10m, ramps down over 2m."""
    stages = []
    for item in value.split(","):
        target, _, duration = item.partition(":")
        if not target.strip().isdigit() or not duration:
            raise SystemExit(f"Cannot read stage {item!r}; use <rate>:<duration>, for example 10:2m")
        duration_seconds(duration.strip())
        stages.append({"target": int(target), "duration": duration.strip()})
    return stages


def requested_load(rate: int, duration: str, stages: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Iterations the schedule asks for, so the result can say how many the server absorbed."""
    if not stages:
        seconds = duration_seconds(duration)
        return {"seconds": seconds, "iterations": rate * seconds, "peak_per_second": rate}
    seconds = iterations = 0.0
    previous = 0
    for stage in stages:
        stage_seconds = duration_seconds(stage["duration"])
        iterations += (previous + stage["target"]) / 2 * stage_seconds
        seconds += stage_seconds
        previous = stage["target"]
    return {"seconds": seconds, "iterations": iterations, "peak_per_second": max(stage["target"] for stage in stages)}


async def timed(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> tuple[httpx.Response, float]:
    started = time.perf_counter()
    response = await client.request(method, url, **kwargs)
    return response, (time.perf_counter() - started) * 1000


async def profile_read_path(
    args: argparse.Namespace, client: httpx.AsyncClient, probe: DatabaseProbe, openapi: dict[str, Any]
) -> Profiled:
    fixtures = await discover_fixtures(client, agent_name=args.agent_name, tenant=args.tenant or os.getenv("TENANT"))
    plan = plan_routes(openapi, fixtures, include_provider_bound=args.include_provider_bound)
    endpoints: dict[str, dict[str, Any]] = {}
    failing: list[dict[str, Any]] = []
    targets = []
    for target in plan.targets:
        requests = args.provider_bound_requests if target.provider_bound else args.profile_requests
        # Warm caches first so the count reflects steady state, not first use.
        statuses = {(await client.get(target.url)).status_code for _ in range(2)}
        if statuses != {200}:
            # Left out of the load phase, but kept in the result: the acceptance check decides
            # whether this failure was expected.
            failing.append({"route": target.route, "status": sorted(statuses)[-1]})
            continue
        await probe.start()
        durations = []
        for _ in range(requests):
            response, duration = await timed(client, "GET", target.url)
            response.raise_for_status()
            durations.append(duration)
        sample = Sample(route=target.route)
        sample.add(await probe.stop(), requests, durations)
        endpoints[target.operation_id] = sample.values()
        targets.append(asdict(target))
    return Profiled(
        coverage={
            "operations": plan.get_routes,
            "measured": len(targets),
            "excluded": plan.excluded,
            "uncovered": plan.uncovered,
            "failing": failing,
        },
        endpoints=endpoints,
        k6_script="read_path.js",
        k6_plan_variable="TARGETS_PATH",
        k6_plan=targets,
        k6_iterations=len(targets),
    )


async def profile_write_path(
    args: argparse.Namespace, client: httpx.AsyncClient, probe: DatabaseProbe, openapi: dict[str, Any]
) -> Profiled:
    fixtures = await discover_fixtures(client, agent_name=args.agent_name, tenant=args.tenant or os.getenv("TENANT"))
    run_id = f"r{uuid.uuid4().hex[:10]}"
    samples: dict[str, Sample] = {}
    failing: list[dict[str, Any]] = []
    working = []
    for cycle in load_cycles():
        failed = False
        # The first pass warms caches and is not counted.
        for attempt in range(args.profile_cycles + 1):
            variables: dict[str, Any] = {**fixtures, "unique": f"{run_id}s{attempt}"}
            for step in cycle["steps"]:
                url = render(step["path"], variables)
                # Counting resets statistics before every request, which slows the request itself,
                # so this profile takes its latency from the k6 phase only.
                await probe.start()
                response, _ = await timed(
                    client,
                    step["method"],
                    url,
                    params=render(step["query"], variables) if "query" in step else None,
                    json=render(step["body"], variables) if "body" in step else None,
                )
                work = await probe.stop()
                problems = (
                    mismatches(step, response.json() if response.content else None, variables)
                    if response.is_success
                    else []
                )
                if not response.is_success or problems:
                    failure = {"route": f"{step_id(cycle, step)} ({step_route(step)})", "status": response.status_code}
                    if problems:
                        failure["reason"] = "; ".join(problems)
                    failing.append(failure)
                    failed = True
                    break
                for name, dotted_path in step.get("capture", {}).items():
                    variables[name] = extract(response.json(), dotted_path)
                if attempt > 0:
                    samples.setdefault(step_id(cycle, step), Sample(route=step_route(step))).add(work, 1, [])
            if failed:
                break
        if failed:
            for step in cycle["steps"]:
                samples.pop(step_id(cycle, step), None)
        else:
            working.append(cycle)

    write_operations, called = write_coverage(openapi, working)
    return Profiled(
        coverage={
            "operations": write_operations,
            "measured": called,
            "excluded": [],
            "uncovered": [],
            "failing": failing,
        },
        endpoints={name: sample.values() for name, sample in samples.items()},
        k6_script="write_path.js",
        k6_plan_variable="CYCLES_PATH",
        k6_plan={"fixtures": fixtures, "run_id": run_id, "cycles": working},
        k6_iterations=len(working),
    )


async def profile_chat(
    args: argparse.Namespace, client: httpx.AsyncClient, probe: DatabaseProbe, openapi: dict[str, Any]
) -> Profiled:
    del openapi
    agent_id = await discover_agent_id(client, args.agent_name)
    run_id = f"r{uuid.uuid4().hex[:10]}"
    route = "POST /api/v1/agents/{agent_id}/chat"
    expected_answer = expected_reply(args.stub_tokens) if args.inference == INFERENCE_MOCKED else None
    sample = Sample(route=route)
    failing: list[dict[str, Any]] = []
    stop_before_load = None
    # The first turn warms caches and is not counted. With mocked inference it is also the proof
    # that the server is routed to the stand-in provider.
    for turn in range(args.profile_turns + 1):
        body = {"message": "ping", "message_id": f"msg_{run_id}s{turn}", "stream": True}
        if args.chat_model:
            body["model"] = args.chat_model
        await probe.start()
        response = await client.post(f"/api/v1/agents/{agent_id}/chat", json=body, timeout=120)
        await asyncio.sleep(CHAT_SETTLE_SECONDS)
        work = await probe.stop()
        outcome = turn_outcome(parse_events(response.text), expected_answer) if response.is_success else "failed"
        if outcome != COMPLETED:
            failing.append({"route": route, "status": response.status_code, "reason": f"serial turn {turn}: {outcome}"})
            stop_before_load = f"serial chat turn {turn} ended as {outcome}"
            if turn == 0 and args.inference == INFERENCE_MOCKED:
                stop_before_load += "; the server did not answer with the stand-in provider's reply"
            break
        if turn > 0:
            sample.add(work, 1, [])
    bearer = auth_mode(args) == "bearer"
    if bearer and args.chat_users:
        print(
            "warning: a bearer token is one user, so --chat-users is ignored and the per-user stream cap "
            "bounds concurrent turns",
            file=sys.stderr,
        )
    return Profiled(
        coverage={
            "operations": 1,
            "measured": 0 if failing else 1,
            "excluded": [],
            "uncovered": [],
            "failing": failing,
        },
        endpoints={} if failing else {CHAT_TURN: sample.values()},
        k6_script="chat.js",
        k6_plan_variable="CHAT_PATH",
        k6_plan={
            "agent_id": agent_id,
            "model": args.chat_model,
            "users": 0 if bearer else args.chat_users,
            "run_id": run_id,
            "expected_answer": expected_answer,
        },
        k6_iterations=1,
        k6_duration="60s",
        k6_extra_metrics=(
            "chat_prep_ms",
            "chat_first_token_ms",
            "chat_provider_first_token_ms",
            "chat_completed",
            "chat_rejected",
            "chat_cancelled",
            "chat_wrong_answer",
        ),
        stop_before_load=stop_before_load,
    )


PROFILES = {READ_PATH: profile_read_path, WRITE_PATH: profile_write_path, CHAT: profile_chat}


async def profile_serially(args: argparse.Namespace) -> tuple[Profiled, float | None]:
    probe = await DatabaseProbe.open(args)
    try:
        async with httpx.AsyncClient(base_url=args.base_url, headers=request_headers(args), timeout=60) as client:
            # Deployments that do not serve the document take one exported from the same commit.
            if args.openapi:
                openapi = json.loads(args.openapi.read_text())
            else:
                openapi = (await client.get("/openapi.json")).raise_for_status().json()
            idle = await probe.idle_queries_per_second()
            return await PROFILES[args.profile](args, client, probe, openapi), idle
    finally:
        await probe.close()


def run_k6(args: argparse.Namespace, profiled: Profiled, watch: InfrastructureWatch) -> dict[str, Any]:
    """Apply the load and return what k6 measured, including its exit code.

    A non-zero exit never discards the summary: the numbers are kept and the
    acceptance check fails the run.
    """
    if shutil.which("k6") is None:
        raise SystemExit("k6 is not installed (https://grafana.com/docs/k6/latest/set-up/install-k6/)")
    stages = parse_stages(args.stages) if args.stages else None
    rate = args.rate or DEFAULT_RATE[args.profile]
    duration = args.duration or profiled.k6_duration or f"{math.ceil(args.samples * profiled.k6_iterations / rate)}s"
    max_vus = args.max_vus or DEFAULT_MAX_VUS[args.profile]
    requested = requested_load(rate, duration, stages)
    load: dict[str, Any] = {
        # Requests per second for read_path; cycles per second for write_path; turns per second for chat.
        "rate_per_second": None if stages else rate,
        "duration": None if stages else duration,
        "stages": stages,
        "max_vus": max_vus,
        "requested_iterations": round(requested["iterations"]),
        "requested_per_second": round(requested["iterations"] / requested["seconds"], 2),
        "peak_requested_per_second": requested["peak_per_second"],
    }
    with tempfile.TemporaryDirectory() as directory:
        plan_path = Path(directory) / "plan.json"
        plan_path.write_text(json.dumps(profiled.k6_plan))
        summary_path = Path(directory) / "summary.json"
        environment = {
            **os.environ,
            "BASE_URL": args.base_url,
            "RATE": str(rate),
            "DURATION": duration,
            "STAGES": json.dumps(stages) if stages else "",
            "MAX_VUS": str(max_vus),
            profiled.k6_plan_variable: str(plan_path),
            "SUMMARY_PATH": str(summary_path),
            "TENANT": args.tenant or "",
            "USER_ID": args.user_id or "",
        }
        with watch:
            completed = subprocess.run(["k6", "run", "--quiet", str(LOAD_DIR / profiled.k6_script)], env=environment)
        load["k6_exit_code"] = completed.returncode
        if not summary_path.exists():
            return {**load, "endpoints": {}}
        metrics = json.loads(summary_path.read_text())["metrics"]

    def values(name: str) -> dict[str, Any]:
        return metrics.get(name, {}).get("values", {})

    per_endpoint = {}
    for name in profiled.endpoints:
        checks = values(f"checks{{name:{name}}}")
        checked = checks.get("passes", 0) + checks.get("fails", 0)
        duration_values = values(f"http_req_duration{{name:{name}}}")
        # k6 reports zeros for an operation it never called; None keeps that from reading as a fast success.
        per_endpoint[name] = {
            "p50_ms": round(duration_values["med"], 1) if checked else None,
            "p95_ms": round(duration_values["p(95)"], 1) if checked else None,
            "error_rate": round(values(f"http_req_failed{{name:{name}}}")["rate"], 4) if checked else None,
            "check_rate": round(checks["rate"], 4) if checked else None,
            "checks": checked,
        }
    for name in profiled.k6_extra_metrics:
        metric = values(name)
        if "med" in metric:
            load[name.removesuffix("_ms") + "_p50_ms"] = round(metric["med"], 1)
            load[name.removesuffix("_ms") + "_p95_ms"] = round(metric["p(95)"], 1)
        elif "rate" in metric:
            load[name + "_rate"] = round(metric["rate"], 4)
    completed_iterations = int(values("iterations").get("count", 0))
    # Iterations k6 could not start on schedule: the server fell behind the arrival rate.
    dropped = int(values("dropped_iterations").get("count", 0))
    request_duration = values("http_req_duration")
    all_checks = values("checks")
    return {
        **load,
        "completed_iterations": completed_iterations,
        "achieved_per_second": round(completed_iterations / requested["seconds"], 2),
        "dropped_iterations": dropped,
        "dropped_iteration_rate": round(dropped / max(1, dropped + completed_iterations), 4),
        "requests": int(values("http_reqs").get("count", 0)),
        "p50_ms": round(request_duration["med"], 1) if request_duration else None,
        "p95_ms": round(request_duration["p(95)"], 1) if request_duration else None,
        "p99_ms": round(request_duration["p(99)"], 1) if request_duration else None,
        "error_rate": round(values("http_req_failed")["rate"], 4) if values("http_req_failed") else None,
        "check_rate": round(all_checks["rate"], 4) if all_checks else None,
        "endpoints": per_endpoint,
    }


def load_acceptance(args: argparse.Namespace) -> dict[str, Any]:
    limits = json.loads((LOAD_DIR / "acceptance.json").read_text())[args.profile]
    override = args.acceptance or overlay_file("acceptance.json")
    if override is not None:
        limits = {**limits, **json.loads(override.read_text()).get(args.profile, {})}
    return limits


# (limit in acceptance.json, measurement in the result's load section, direction, description)
LOAD_LIMITS = (
    ("max_error_rate", "error_rate", "max", "request error rate"),
    ("min_check_rate", "check_rate", "min", "check pass rate"),
    ("max_dropped_iteration_rate", "dropped_iteration_rate", "max", "dropped iteration rate"),
    ("min_completed_rate", "chat_completed_rate", "min", "completed chat turn rate"),
    ("max_rejected_rate", "chat_rejected_rate", "max", "rejected chat turn rate"),
)


def acceptance_violations(result: dict[str, Any], limits: dict[str, Any]) -> list[str]:
    """Return one line per reason this run must not be read as a pass."""
    violations = []
    known_failing = limits.get("known_failing", {})
    for entry in result["coverage"]["failing"]:
        if known_failing.get(entry["route"]) != entry["status"]:
            violations.append(f"{entry['route']}: {entry.get('reason') or 'returned ' + str(entry['status'])}")
    if result["stopped_before_load"]:
        violations.append(f"No load was applied: {result['stopped_before_load']}")
        return violations
    if not result["endpoints"]:
        violations.append("The workload is empty: no operation could be measured")
        return violations
    if result.get("serial_only"):
        # Counting run (the PR checkout-budget job): no load was applied on purpose, so nothing under load is judged.
        return violations
    load = result["load"]
    if load["k6_exit_code"] != 0:
        violations.append(f"k6 exited {load['k6_exit_code']}")
    if "requests" not in load:
        violations.append("k6 wrote no summary, so nothing was measured under load")
        return violations
    if not load["completed_iterations"]:
        violations.append("k6 completed no iterations")
    for values in result["endpoints"].values():
        if not values["checks"]:
            violations.append(f"{values['route']}: no request was made under load")
    for limit, measurement, direction, description in LOAD_LIMITS:
        if limit not in limits:
            continue
        value = load.get(measurement)
        if value is None:
            violations.append(f"Missing measurement: {description}")
        elif (direction == "max" and value > limits[limit]) or (direction == "min" and value < limits[limit]):
            bound = "at most" if direction == "max" else "at least"
            violations.append(f"{description} is {value:.2%} ({bound} {limits[limit]:.2%} allowed)")
    return violations


def send_to_datadog(result: dict[str, Any]) -> None:
    api_key = os.getenv("DD_API_KEY")
    if not api_key:
        raise SystemExit("--datadog requires DD_API_KEY")
    timestamp = int(time.time())
    # Every series carries every tag: a dashboard filter on a tag hides series that lack it, even when
    # the filter is set to "all", and a deployed run has no branch and may have no known commit.
    base_tags = [
        f"profile:{result['profile']}",
        f"env:{result['environment']}",
        f"run_id:{result['run_id']}",
        f"git_sha:{result['commit'][:9] if result['commit'] else 'unknown'}",
        f"branch:{result['branch'] or 'none'}",
    ]
    series = [
        {
            "metric": f"agentflow.loadtest.{metric}",
            "type": DATADOG_GAUGE,
            "points": [{"timestamp": timestamp, "value": values[metric]}],
            "tags": [*base_tags, f"operation:{name}"],
        }
        for name, values in result["endpoints"].items()
        for metric in DATADOG_METRICS
        if values.get(metric) is not None
    ]
    # Run-level numbers (throughput, overall latency, chat timings, coverage) under their own prefix.
    coverage = result["coverage"]
    run_level = {
        **(result["load"] or {}),
        "operations": coverage["operations"],
        "measured": coverage["measured"],
        "excluded": len(coverage["excluded"]),
        "uncovered": len(coverage["uncovered"]),
        "failing": len(coverage["failing"]),
        "acceptance_violations": len(result["acceptance"]["violations"]) + len(result["budget"]["violations"]),
    }
    series += [
        {
            "metric": f"agentflow.loadtest.run.{key}",
            "type": DATADOG_GAUGE,
            "points": [{"timestamp": timestamp, "value": value}],
            "tags": base_tags,
        }
        for key, value in run_level.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    response = httpx.post(
        f"https://api.{os.getenv('DD_SITE', 'datadoghq.com')}/api/v2/series",
        headers={"DD-API-KEY": api_key},
        json={"series": series},
        timeout=30,
    )
    response.raise_for_status()
    print(f"Sent {len(series)} series to Datadog")


def budget_violations(result: dict[str, Any], budget: dict[str, Any]) -> list[str]:
    """Return one line per operation over its checkout budget or route with no fixture and no entry."""
    violations = []
    for name, values in result["endpoints"].items():
        allowed = budget["allowed"].get(name, budget["default_max_checkouts"])
        # A whole extra checkout, so an occasional cache refresh during the sample does not trip the gate.
        if values["checkouts_per_request"] >= allowed + 1:
            violations.append(f"{values['route']}: {values['checkouts_per_request']:g} checkouts (allowed {allowed:g})")
        # Peak concurrent leases are exact (no cache noise), so the limit holds with no slack.
        max_concurrent = budget.get("max_concurrent", {}).get(name)
        peak = values.get("peak_concurrent_leases")
        if max_concurrent is not None and peak is not None and peak > max_concurrent:
            violations.append(
                f"{values['route']}: {peak} concurrent tenant sessions in one request (allowed {max_concurrent})"
            )
    known_uncovered = set(budget["uncovered"])
    for entry in result["coverage"]["uncovered"]:
        if entry["route"] not in known_uncovered:
            violations.append(f"{entry['route']}: not measured ({entry['reason']})")
    return violations


def write_budget(result: dict[str, Any], path: Path, *, default_max_checkouts: int) -> None:
    budget = {
        "default_max_checkouts": default_max_checkouts,
        "allowed": {
            name: values["checkouts_per_request"]
            for name, values in sorted(result["endpoints"].items())
            if values["checkouts_per_request"] > default_max_checkouts
        },
        "uncovered": sorted(entry["route"] for entry in result["coverage"]["uncovered"]),
    }
    # Record peak concurrency only where one request holds more than one tenant session at once.
    max_concurrent = {
        name: values["peak_concurrent_leases"]
        for name, values in sorted(result["endpoints"].items())
        if (values.get("peak_concurrent_leases") or 0) > 1
    }
    if max_concurrent:
        budget["max_concurrent"] = max_concurrent
    path.write_text(json.dumps(budget, indent=2) + "\n")
    print(f"Wrote {path}: {len(budget['allowed'])} over the default, {len(budget['uncovered'])} uncovered")


def resolve_inference(args: argparse.Namespace) -> str:
    """Inference is never implied: each profile states whether a model is called and which kind."""
    mode = args.inference or (INFERENCE_MOCKED if args.profile == CHAT else INFERENCE_NONE)
    if args.profile == CHAT and mode == INFERENCE_NONE:
        raise SystemExit("The chat profile calls a model; use --inference mocked or --inference real")
    if args.profile != CHAT and mode != INFERENCE_NONE:
        raise SystemExit(f"The {args.profile} profile calls no model; --inference applies to the chat profile")
    if mode == INFERENCE_REAL and not args.allow_real_inference:
        raise SystemExit("--inference real spends provider budget; confirm with --allow-real-inference")
    return mode


def command_run(args: argparse.Namespace) -> int:
    if not args.latency_only and not args.database_url:
        raise SystemExit("Set DATABASE_URL or pass --database-url, or use --latency-only for a deployed environment")
    if args.write_budget is not None and args.enforce_budget:
        raise SystemExit("--write-budget records the current counts; it cannot be combined with --enforce-budget")
    args.inference = resolve_inference(args)
    limits = load_acceptance(args)
    watch = InfrastructureWatch(
        ecs_service=args.ecs_service, aurora_cluster=args.aurora_cluster, region=args.aws_region
    )
    started_at = datetime.now(timezone.utc)
    profiled, idle = asyncio.run(profile_serially(args))
    if idle:
        print(
            f"warning: {idle} queries/s while idle; per-request counts include background work "
            "(run the API with WORKER_MODE=web)",
            file=sys.stderr,
        )
    # Queries without any reported checkout mean the server is not emitting pool metrics.
    checkout_metrics = not args.latency_only and (
        any(values["checkouts_per_request"] for values in profiled.endpoints.values())
        or not any(values["queries_per_request"] for values in profiled.endpoints.values())
    )
    if not checkout_metrics:
        for values in profiled.endpoints.values():
            values["checkouts_per_request"] = values["connection_hold_ms_per_request"] = None
        if not args.latency_only:
            print("warning: no pool checkout metrics received; see the server requirements in --help", file=sys.stderr)
    load = None
    if profiled.endpoints and profiled.stop_before_load is None and not args.serial_only:
        load = run_k6(args, profiled, watch)

    # The local checkout says nothing about what a deployed environment is running.
    recorded_at = datetime.now(timezone.utc)
    commit = args.commit if args.latency_only else git("rev-parse", "HEAD")
    load_endpoints = load["endpoints"] if load else {}
    unmeasured_under_load = {"p50_ms": None, "p95_ms": None, "error_rate": None, "check_rate": None, "checks": 0}
    result = {
        "run_id": args.run_id,
        "profile": args.profile,
        "environment": args.environment,
        "commit": commit,
        "branch": None if args.latency_only else git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": None if args.latency_only else bool(git("status", "--porcelain", "--untracked-files=no")),
        "started_at": started_at.isoformat(timespec="seconds"),
        "recorded_at": recorded_at.isoformat(timespec="seconds"),
        "authentication": auth_mode(args),
        "inference": {
            "mode": args.inference,
            # What the stand-in was started with. The observed provider time is load.chat_provider_first_token_*.
            "stand_in": {
                "first_token_ms": args.stub_first_token_ms,
                "tokens": args.stub_tokens,
                "token_interval_ms": args.stub_token_interval_ms,
            }
            if args.inference == INFERENCE_MOCKED
            else None,
        },
        "workload": {
            "serial": {
                "requests_per_route": args.profile_requests,
                "cycles_per_object_type": args.profile_cycles,
                "chat_turns": args.profile_turns,
            },
            "samples_per_operation": args.samples,
            "chat_users": args.chat_users if args.profile == CHAT else None,
            "chat_model": args.chat_model if args.profile == CHAT else None,
        },
        "dataset": json.loads(args.dataset.read_text()) if args.dataset else None,
        "idle_statements_per_second": idle,
        "checkout_metrics": checkout_metrics,
        "coverage": profiled.coverage,
        "stopped_before_load": profiled.stop_before_load,
        "serial_only": args.serial_only,
        "load": {key: value for key, value in load.items() if key != "endpoints"} if load else None,
        "endpoints": {
            name: {**values, **load_endpoints.get(name, unmeasured_under_load)}
            for name, values in profiled.endpoints.items()
        },
        "infrastructure": watch.report(),
    }
    result["acceptance"] = {"limits": limits, "violations": acceptance_violations(result, limits)}

    budget_name = f"checkout_budget.{args.profile}.json"
    budget_path = args.budget or overlay_file(budget_name) or LOAD_DIR / budget_name
    budget = []
    if args.enforce_budget:
        if checkout_metrics:
            budget = budget_violations(result, json.loads(budget_path.read_text()))
        else:
            budget = ["Missing measurement: no pool checkout metrics, so the checkout budget could not be checked"]
    result["budget"] = {"enforced": args.enforce_budget, "violations": budget}

    # Keyed by run as well as commit, so repeating a run adds a result instead of replacing one.
    results_dir = args.results_dir / args.profile
    results_dir.mkdir(parents=True, exist_ok=True)
    output = results_dir / f"{commit[:9] if commit else args.environment}-{args.run_id}.json"
    output.write_text(json.dumps(result, indent=2) + "\n")
    coverage = result["coverage"]
    print(
        f"Wrote {output}: measured {coverage['measured']} of {coverage['operations']} {MEASURED_KIND[args.profile]} "
        f"({len(coverage['excluded'])} excluded, {len(coverage['uncovered'])} uncovered, "
        f"{len(coverage['failing'])} failing)"
    )
    if args.datadog:
        send_to_datadog(result)
    if args.write_budget is not None:
        if not checkout_metrics:
            raise SystemExit("--write-budget needs pool checkout metrics")
        write_budget(result, budget_path, default_max_checkouts=args.write_budget)

    violations = [*result["acceptance"]["violations"], *budget]
    if violations:
        print(f"\n{args.profile}: {len(violations)} acceptance violations:", file=sys.stderr)
        print("\n".join(f"  {line}" for line in violations), file=sys.stderr)
        return 1
    print(f"{args.profile}: accepted" + (", checkout budget holds" if args.enforce_budget else ""))
    return 0


def format_change(base: float | None, head: float | None) -> str:
    if base is None or head is None:
        return "n/a"
    if base == head:
        return f"{head:g}"
    return f"{base:g} → {head:g}"


def run_label(result: dict[str, Any]) -> str:
    version = result["commit"][:9] if result["commit"] else "unknown commit"
    return f"`{version}` ({result['branch'] or result['environment']})"


def command_compare(args: argparse.Namespace) -> int:
    base = json.loads(args.base.read_text())
    head = json.loads(args.head.read_text())
    if base["profile"] != head["profile"]:
        raise SystemExit(f"Cannot compare {base['profile']} with {head['profile']}")
    counted = ("checkouts_per_request", "queries_per_request")
    shared = [name for name in head["endpoints"] if name in base["endpoints"]]
    changed = [
        name for name in shared if any(base["endpoints"][name][key] != head["endpoints"][name][key] for key in counted)
    ]
    # Without database counts on both sides there is nothing to filter on, so show every route.
    has_counts = base["checkout_metrics"] and head["checkout_metrics"]
    print(f"{head['profile']}: base {run_label(base)} vs head {run_label(head)}")
    if has_counts:
        print(f"{len(changed)} of {len(shared)} shared operations changed database work per request.")
    summary = ", ".join(
        f"{key.removesuffix('_ms')} {format_change((base['load'] or {}).get(key), (head['load'] or {}).get(key))} ms"
        for key in ("p50_ms", "p95_ms", "p99_ms")
    )
    print(f"Under load, all operations: {summary}.\n")
    print("| Operation | Checkouts/request | Queries/request | Hold ms/request | Serial p50 ms | Load p95 ms |")
    print("|---|---|---|---|---|---|")
    for name in shared if args.all or not has_counts else changed:
        base_values, head_values = base["endpoints"][name], head["endpoints"][name]
        columns = [
            format_change(base_values[key], head_values[key])
            for key in (*counted, "connection_hold_ms_per_request", "serial_p50_ms", "p95_ms")
        ]
        print(f"| {head_values['route']} | {' | '.join(columns)} |")
    for label, only in (("Only in head", head), ("Only in base", base)):
        other = base if only is head else head
        routes = [values["route"] for key, values in only["endpoints"].items() if key not in other["endpoints"]]
        if routes:
            print(f"\n{label}: {', '.join(routes)}")
    return 0


def command_summary(args: argparse.Namespace) -> int:
    """Print a Markdown digest of every result under a results directory, newest per profile."""
    paths = sorted(args.results_dir.glob("*/*.json"), key=lambda path: path.stat().st_mtime)
    latest = {path.parent.name: path for path in paths if path.parent.name in PROFILES}
    if not latest:
        print("No load profile results were written.")
        return 0
    for profile, path in sorted(latest.items()):
        result = json.loads(path.read_text())
        coverage, load = result["coverage"], result["load"]
        violations = [*result["acceptance"]["violations"], *result["budget"]["violations"]]
        print(f"### {profile} at {run_label(result)}: {'not accepted' if violations else 'accepted'}\n")
        print(
            f"Run `{result['run_id']}`, {result['authentication']} authentication, "
            f"inference {result['inference']['mode']}. "
            f"Measured {coverage['measured']} of {coverage['operations']} {MEASURED_KIND[profile]} "
            f"({len(coverage['excluded'])} excluded, {len(coverage['uncovered'])} without a fixture, "
            f"{len(coverage['failing'])} failing).\n"
        )
        if load and "requests" in load:
            print(
                f"Under load: {load['achieved_per_second']:g} of {load['requested_per_second']:g} requested "
                f"iterations/s achieved, {load['dropped_iterations']} dropped, error rate {load['error_rate']:.2%}, "
                f"p50 {load['p50_ms']:g} ms, p95 {load['p95_ms']:g} ms.\n"
            )
        else:
            print("No load was applied.\n")
        for line in violations:
            print(f"- Violation: {line}")
        if violations:
            print()
        counted = [values for values in result["endpoints"].values() if values["checkouts_per_request"] is not None]
        if counted:
            print("| Operation | Checkouts/request | Queries/request | Load p95 ms |")
            print("|---|---|---|---|")
            for values in sorted(counted, key=lambda values: -values["checkouts_per_request"])[: args.top]:
                load_p95 = "n/a" if values["p95_ms"] is None else f"{values['p95_ms']:g}"
                print(
                    f"| {values['route']} | {values['checkouts_per_request']:g} "
                    f"| {values['queries_per_request']:g} | {load_p95} |"
                )
            print()
        for entry in coverage["failing"]:
            print(f"- Not measured: {entry['route']} {entry.get('reason') or 'returned ' + str(entry['status'])}")
        print()
    return 0


def new_run_id() -> str:
    return f"{datetime.now(timezone.utc):%Y%m%dt%H%M%Sz}-{uuid.uuid4().hex[:4]}"


def main() -> int:
    load_dotenv(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Measure the running server and write a result file")
    run.add_argument("--profile", choices=sorted(PROFILES), default=READ_PATH)
    run.add_argument("--base-url", default="http://127.0.0.1:8000")
    run.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    run.add_argument("--agent-name", default="MainAgent")
    run.add_argument("--tenant", help="x-agentflow-tenant header for local dev-bypass servers")
    run.add_argument("--user-id", help="x-agentflow-user-id header for local dev-bypass servers")
    run.add_argument("--run-id", default=new_run_id(), help="Shared by the profiles of one run; generated by default")
    run.add_argument("--statsd-port", type=int, default=18125, help="UDP port the server sends DogStatsD to")
    run.add_argument("--profile-requests", type=int, default=20, help="read_path: serial requests per route")
    run.add_argument("--profile-cycles", type=int, default=10, help="write_path: serial cycles per object type")
    run.add_argument("--profile-turns", type=int, default=5, help="chat: serial turns when counting")
    run.add_argument(
        "--inference",
        choices=(INFERENCE_NONE, INFERENCE_MOCKED, INFERENCE_REAL),
        help="Whether a model is called: none for read_path and write_path, mocked (default) or real for chat",
    )
    run.add_argument("--allow-real-inference", action="store_true", help="Required with --inference real")
    run.add_argument("--chat-model", default="anthropic/claude-sonnet-4-6", help="chat: model to request")
    run.add_argument("--chat-users", type=int, default=50, help="chat: distinct dev-bypass users to spread turns over")
    run.add_argument("--stub-tokens", type=int, default=DEFAULT_TOKENS, help="chat: the stand-in's --tokens")
    run.add_argument(
        "--stub-first-token-ms", type=float, default=DEFAULT_FIRST_TOKEN_MS, help="chat: the stand-in's setting"
    )
    run.add_argument(
        "--stub-token-interval-ms", type=float, default=DEFAULT_TOKEN_INTERVAL_MS, help="chat: the stand-in's setting"
    )
    run.add_argument(
        "--rate", type=int, help="k6 arrival rate: requests/s for read_path (20), cycles/s for write_path (2)"
    )
    run.add_argument("--samples", type=int, default=30, help="k6 samples per route or cycle; sets the duration")
    run.add_argument("--duration", help="k6 phase duration, overriding --samples")
    run.add_argument(
        "--stages",
        help="Ramp, hold and ramp down instead of a fixed rate: <rate>:<duration>,... for example 10:2m,10:10m,0:2m",
    )
    run.add_argument("--max-vus", type=int, help="k6 virtual users available to keep the arrival rate")
    run.add_argument("--include-provider-bound", action="store_true", help="Include routes that call providers")
    run.add_argument("--provider-bound-requests", type=int, default=3)
    run.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    run.add_argument("--dataset", type=Path, help="Manifest written by seed.py, recorded in the result")
    run.add_argument("--openapi", type=Path, help="OpenAPI document to use when the server does not serve one")
    run.add_argument("--datadog", action="store_true", help="Also send the result as Datadog gauges (DD_API_KEY)")
    run.add_argument("--environment", default="local", help="Name of the environment under test")
    run.add_argument(
        "--latency-only",
        action="store_true",
        help="Skip database counts, for servers whose database this process cannot reach. Says nothing about "
        "inference: see --inference",
    )
    run.add_argument("--commit", help="Commit the deployed environment is running, when known (--latency-only)")
    run.add_argument("--ecs-service", help="<cluster>/<service> to record task counts, scaling and CPU/memory for")
    run.add_argument("--aurora-cluster", help="Aurora cluster identifier to record connections and load for")
    run.add_argument("--aws-region", help="Region for --ecs-service and --aurora-cluster (default: AWS configuration)")
    run.add_argument("--acceptance", type=Path, help="Limits overriding acceptance.json for this run")
    run.add_argument("--budget", type=Path, help="Defaults to checkout_budget.<profile>.json next to this script")
    run.add_argument("--enforce-budget", action="store_true", help="Also fail when a route breaks the checkout budget")
    run.add_argument(
        "--serial-only",
        action="store_true",
        help="Count checkouts in the serial phase and skip the k6 load phase. The counts are deterministic, so this "
        "is what pull requests gate on (--enforce-budget); latency and error rates under load need the full run",
    )
    run.add_argument(
        "--write-budget",
        type=int,
        metavar="DEFAULT_MAX_CHECKOUTS",
        help="Record operations currently over this many checkouts per request as the allowed exceptions",
    )
    run.set_defaults(handler=command_run)

    compare = commands.add_parser("compare", help="Print a Markdown table comparing two result files")
    compare.add_argument("base", type=Path)
    compare.add_argument("head", type=Path)
    compare.add_argument("--all", action="store_true", help="Include operations whose database work did not change")
    compare.set_defaults(handler=command_compare)

    summary = commands.add_parser("summary", help="Print a Markdown digest of the newest result per profile")
    summary.add_argument("results_dir", type=Path, nargs="?", default=DEFAULT_RESULTS_DIR)
    summary.add_argument("--top", type=int, default=10, help="Operations to list per profile, by checkouts")
    summary.set_defaults(handler=command_summary)

    args = parser.parse_args()
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
