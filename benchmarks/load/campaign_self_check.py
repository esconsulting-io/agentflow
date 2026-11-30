"""Exercise campaign routing, reports and cleanup against a controlled API, with real k6."""

import asyncio
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import httpx
import psutil
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from benchmarks.load.campaign_api import CampaignAPI  # noqa: E402
from benchmarks.load.campaign_config import Campaign  # noqa: E402
from benchmarks.load.campaign_results import assess  # noqa: E402
from benchmarks.load.self_check import COMPLETED, Checks, chat_stream  # noqa: E402


class CampaignStandIn:
    def __init__(self) -> None:
        self.conversations: dict[tuple[str, str], dict] = {}
        self.seen: set[tuple[str, str]] = set()
        self.active: dict[str, int] = {}
        self.overlap = False
        self.fail_tenant: str | None = None
        self.fail_cleanup = False
        self.requests = 0
        self.unrelated = {"id": uuid.uuid4().hex, "origin_id": "unrelated", "owner_user_id": "user_a"}
        self.conversations[("alpha", self.unrelated["id"])] = self.unrelated
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.base_url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        app = Starlette(routes=[Route("/{path:path}", self.handle, methods=["GET", "POST", "DELETE"])])
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.socket]}, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Campaign stand-in did not start")
            time.sleep(0.02)

    async def handle(self, request: Request) -> Response:
        self.requests += 1
        if request.headers.get("Authorization") == "Bearer expired:token":
            return JSONResponse({"error": "expired credential"}, status_code=401)
        tenant, user = request.headers.get("Authorization", "").removeprefix("Bearer ").split(":")
        # The controlled bearer contract deliberately refuses header impersonation and wrong-tenant credentials.
        if tenant != request.headers.get("x-agentflow-tenant") or request.headers.get("x-agentflow-user-id"):
            return JSONResponse({"error": "wrong identity"}, status_code=403)
        path, method = request.url.path, request.method
        measured = "k6/" in request.headers.get("user-agent", "").lower()
        if measured:
            self.seen.add((tenant, user))
        if path == "/api/v1/agents":
            # A machine campaign must succeed without entering the human-only catalog.
            return JSONResponse({"error": "human session required"}, status_code=403)
        if path == "/api/v1/conversations":
            if method == "GET":
                return JSONResponse(
                    {
                        "conversations": [
                            item
                            for (name, _), item in self.conversations.items()
                            if name == tenant and item["owner_user_id"] == user
                        ]
                    }
                )
            body = await request.json()
            if body["agent_id"] != f"agent-{tenant}":
                return JSONResponse({"error": "wrong agent"}, status_code=403)
            found = next(
                (
                    item
                    for (name, _), item in self.conversations.items()
                    if name == tenant and item["origin_id"] == body["origin_id"]
                ),
                None,
            )
            created = found is None
            if found is None:
                found = {**body, "id": uuid.uuid4().hex, "owner_user_id": user}
                self.conversations[(tenant, found["id"])] = found
            return JSONResponse({"conversation": found, "created": created})
        if path.startswith("/api/v1/conversations/"):
            identifier = path.split("/")[4]
            found = self.conversations.get((tenant, identifier))
            if found is None or found["owner_user_id"] != user:
                return JSONResponse({"error": "not found"}, status_code=404)
            if path.endswith("/runs"):
                return JSONResponse({"runs": [], "total": 0})
            if path.endswith("/timeline"):
                return JSONResponse({"conversation": found, "messages": []})
            if method == "DELETE":
                if self.fail_cleanup:
                    return JSONResponse({"error": "cleanup unavailable"}, status_code=503)
                del self.conversations[(tenant, identifier)]
                return JSONResponse({"success": True, "conversation_id": identifier})
            return JSONResponse(found)
        if path == f"/api/v1/agents/agent-{tenant}/chat":
            body = await request.json()
            found = self.conversations.get((tenant, body["conversation_id"]))
            if found is None or found["owner_user_id"] != user:
                return JSONResponse({"error": "wrong conversation"}, status_code=403)
            self.active[tenant] = self.active.get(tenant, 0) + 1
            if len([name for name, count in self.active.items() if count]) > 1:
                self.overlap = True
            await asyncio.sleep(0.35 if measured else 0)
            self.active[tenant] -= 1
            if measured and self.fail_tenant == tenant:
                return JSONResponse(
                    {"code": "database_busy", "detail": "secret-canary-alpha:user_a", "token": "alpha:user_a"},
                    status_code=503,
                    headers={"X-Request-ID": request.headers.get("X-Request-ID", "missing")},
                )
            stream = chat_stream(COMPLETED)
            for kind, stamp in (("stream_run_started", ".100"), ("delta", ".300"), ("end", ".350")):
                frames = []
                for frame in stream.strip().split("\n\n"):
                    event = json.loads(frame.removeprefix("data: "))
                    if event["type"] == kind:
                        event["timestamp"] = f"2026-01-01T00:00:00{stamp}+00:00"
                    frames.append("data: " + json.dumps(event))
                stream = "\n\n".join(frames) + "\n\n"
            return Response(stream, media_type="text/event-stream")
        return JSONResponse({"error": "unexpected route"}, status_code=404)


def check_campaign_acceptance(checks: Checks) -> None:
    metrics = {
        "campaign_attempts": {"values": {"count": 1000}},
        "campaign_completed": {"values": {"passes": 999, "fails": 1, "rate": 0.999}},
        "campaign_latency_ms": {"values": {"med": 2, "p(95)": 10, "p(99)": 30}},
        "campaign_attempts{tenant:alpha}": {"values": {"count": 999}},
        "campaign_completed{tenant:alpha}": {"values": {"passes": 999, "fails": 0, "rate": 1}},
        "campaign_latency_ms{tenant:alpha}": {"values": {"p(95)": 7}},
        "campaign_attempts{tenant:beta}": {"values": {"count": 1}},
        "campaign_completed{tenant:beta}": {"values": {"passes": 0, "fails": 1, "rate": 0}},
        "campaign_latency_ms{tenant:beta}": {"values": {"p(95)": 999}},
    }
    stage = {"profile": "read_path", "tenants": ["alpha", "beta"], "duration_seconds": 2}
    decision = assess(stage, {"metrics": metrics}, {"read_path": 1000}, 0)
    checks.expect(
        "a globally acceptable error rate cannot hide a failing tenant",
        decision["verdict"] == "Fail" and any("beta" in item for item in decision["violations"]),
        decision,
    )
    checks.expect("global percentiles come from the global distribution", decision["overall"]["p95_ms"] == 10)
    missing = assess(
        stage, {"metrics": {key: value for key, value in metrics.items() if "{" not in key}}, {"read_path": 1000}, 0
    )
    checks.expect(
        "missing tenant measurements are inconclusive, not a performance pass",
        missing["verdict"] == "Inconclusive",
        missing,
    )
    undersupplied = assess(
        {**stage, "tenants": ["alpha"]},
        {
            "metrics": {
                **metrics,
                "dropped_iterations": {"values": {"count": 1}},
                "http_reqs{tenant:alpha,name:conversations}": {"values": {"count": 1}},
                "http_reqs{tenant:alpha,name:conversation}": {"values": {"count": 1}},
                "http_reqs{tenant:alpha,name:timeline}": {"values": {"count": 1}},
            }
        },
        {"read_path": 1000},
        0,
    )
    checks.expect(
        "even sub-threshold generator drops cannot certify the offered workload",
        undersupplied["verdict"] == "Inconclusive"
        and any("generator did not sustain" in item for item in undersupplied["limitations"]),
        undersupplied,
    )


def check_short_lived_credentials(checks: Checks) -> None:
    """Five-minute sessions work without weakening expiry or fixture cleanup."""
    from benchmarks.load.campaign import stage_plan

    server = CampaignStandIn()
    server.start()
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential = root / "credential.py"
            credential.write_text(
                "import json,time\n"
                "print(json.dumps({'token':'alpha:user_a','tenant':'alpha','user_id':'user_a',"
                "'scope_key':'tenant:alpha','expires_at':int(time.time())+300}))\n"
            )
            config = Campaign.model_validate(
                {
                    "base_url": server.base_url,
                    "environment": "self-check",
                    "deployed_commit": "a" * 40,
                    "image_digest": "self-check",
                    "duration_seconds": 30,
                    "drain_seconds": 10,
                    "profiles": ["read_path"],
                    "seed_conversations": 1,
                    "max_chat_turns": 0,
                    "tenants": [
                        {
                            "name": "alpha",
                            "agent_id": "agent-alpha",
                            "actors": [{"name": "user_a", "credential_command": [sys.executable, str(credential)]}],
                        }
                    ],
                }
            )
            for name, duration in (("short", 30), ("too-long", 300)):
                target = root / name
                target.mkdir()
                api = CampaignAPI(config.model_copy(update={"duration_seconds": duration}), target, uuid.uuid4().hex)
                before = server.requests
                try:
                    if duration == 300:
                        rejected = False
                        try:
                            api.prepare()
                        except RuntimeError:
                            rejected = True
                        checks.expect(
                            "unsupported token lifetime fails before fixture requests",
                            rejected and server.requests == before,
                        )
                        continue
                    prepared = api.prepare()
                    try:
                        plan = stage_plan(api, prepared, {"tenants": ["alpha"], "profile": "read_path", "id": "short"})
                        checks.expect(
                            "five-minute machine sessions admit a thirty-second stage",
                            plan["tenants"][0]["actors"][0]["token"] == "alpha:user_a",
                        )
                    except RuntimeError as error:
                        checks.expect("five-minute machine sessions admit a thirty-second stage", False, str(error))
                    key = ("alpha", "user_a")
                    api.credentials[key] = api.credentials[key].model_copy(
                        update={"token": "expired:token", "expires_at": 0}
                    )
                    try:
                        created = api.create(*key)
                        checks.expect(
                            "fixture preparation renews an expired session without changing its owner",
                            created["user_id"] == "user_a",
                        )
                    except (RuntimeError, httpx.HTTPError) as error:
                        checks.expect(
                            "fixture preparation renews an expired session without changing its owner",
                            False,
                            type(error).__name__,
                        )
                finally:
                    checks.expect("short-lived credential fixtures remain removable", api.cleanup()["remaining"] == 0)
    finally:
        server.server.should_exit = True
        server.thread.join(timeout=10)
        server.socket.close()


def check_campaign(checks: Checks) -> None:
    check_short_lived_credentials(checks)
    check_campaign_acceptance(checks)
    check_campaign_launch(checks)
    server = CampaignStandIn()
    server.start()
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential = root / "credential.py"
            credential.write_text(
                "import json,os,time\n"
                "tenant,actor=os.environ['LOAD_TENANT'],os.environ['LOAD_ACTOR']\n"
                "print(json.dumps({'token':tenant+':'+actor,'tenant':tenant,'user_id':actor,"
                "'scope_key':'tenant:'+tenant,'expires_at':int(time.time())+300}))\n"
            )
            config = {
                "base_url": server.base_url,
                "environment": "self-check",
                "deployed_commit": "a" * 40,
                "image_digest": "self-check",
                "duration_seconds": 2,
                "drain_seconds": 0,
                "max_vus": 5,
                "seed_conversations": 1,
                "read_rates": [8],
                "chat_rates": [4],
                "max_chat_turns": 100,
                "p95_limits_ms": {"read_path": 5000, "chat": 5000, "chat_first_token": 5000},
                "tenants": [
                    {
                        "name": tenant,
                        "agent_id": f"agent-{tenant}",
                        "actors": [
                            {"name": actor, "credential_command": [sys.executable, str(credential)]}
                            for actor in ("user_a", "user_b")
                        ],
                    }
                    for tenant in ("alpha", "beta")
                ],
            }
            manifest = root / "manifest.json"

            def invoke(changes: dict, results: str) -> tuple[subprocess.CompletedProcess, dict, Path]:
                manifest.write_text(json.dumps({**config, **changes}))
                completed = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "benchmarks/load/campaign.py"),
                        "run",
                        str(manifest),
                        "--results-dir",
                        str(root / results),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                files = list((root / results).glob("*/campaign.json"))
                return (
                    completed,
                    json.loads(files[0].read_text()) if files else {},
                    files[0].parent if files else root / results,
                )

            completed, result, output = invoke({}, "pass")
            checks.expect(
                "campaign executes the read/chat single and concurrent tenant matrix",
                completed.returncode == 0 and result.get("status") == "Pass" and len(result.get("stages", [])) == 6,
                completed.stdout + completed.stderr + json.dumps(result),
            )
            checks.expect(
                "chat timings distinguish preparation from run-to-first-text",
                all(
                    stage["overall"]["preparation_p95_ms"] == 100
                    and stage["overall"]["run_to_first_text_p95_ms"] == 200
                    for stage in result["stages"]
                    if stage["profile"] == "chat"
                ),
                result.get("stages"),
            )
            checks.expect(
                "real k6 calls use every configured tenant/user and overlap across tenants",
                server.seen == {(tenant, user) for tenant in ("alpha", "beta") for user in ("user_a", "user_b")}
                and server.overlap,
                server.seen,
            )
            checks.expect(
                "campaign cleanup preserves pre-existing data and removes owned conversations",
                server.conversations == {("alpha", server.unrelated["id"]): server.unrelated}
                and result.get("cleanup") == {"remaining": 0, "errors": []},
                result.get("cleanup"),
            )
            checks.expect(
                "reported users are observed actors rather than virtual-user slots",
                all(count == 2 for item in result.get("stages", []) for count in item["users"].values()),
                result.get("stages"),
            )
            checks.expect(
                "generated report includes each tenant and each comparison",
                all(
                    value in (output / "report.md").read_text()
                    for value in ("alpha", "beta", "multi_same_total", "multi_same_per_tenant")
                ),
            )
            checks.expect(
                "no bearer token is retained in any campaign artifact",
                not any(
                    f"{tenant}:{actor}" in path.read_text()
                    for path in output.rglob("*")
                    if path.is_file()
                    for tenant in ("alpha", "beta")
                    for actor in ("user_a", "user_b")
                ),
            )

            service_tenants = [
                {**tenant, "actors": [{"name": "service", "credential_command": [sys.executable, str(credential)]}]}
                for tenant in config["tenants"]
            ]
            machine, machine_result, machine_output = invoke(
                {"profiles": ["read_path"], "tenants": service_tenants}, "machine"
            )
            checks.expect(
                "one service identity per tenant runs without human discovery and reports identities",
                machine.returncode == 0
                and machine_result.get("status") == "Pass"
                and len(machine_result.get("stages", [])) == 3
                and all(count == 1 for item in machine_result["stages"] for count in item["users"].values())
                and "authenticated identities" in (machine_output / "report.md").read_text()
                and machine_result["cleanup"] == {"remaining": 0, "errors": []},
                machine.stdout + machine.stderr + json.dumps(machine_result),
            )
            manifest.write_text(json.dumps(config))

            # Cleanup must also accept reports written before diagnostics were available.
            legacy = json.loads((output / "campaign.json").read_text())
            for stage in legacy["stages"]:
                stage.pop("max_vus", None)
                for data in [stage["overall"], *stage["tenants"].values()]:
                    data.pop("failure_reasons", None)
                    data.pop("run_to_first_text_p95_ms", None)
            (output / "campaign.json").write_text(json.dumps(legacy))

            # Recover a ledger resource written after the last passing report snapshot.
            api = CampaignAPI(Campaign.model_validate(config), output, result["run_id"])
            api.refresh_credentials(["alpha"], 150)
            api.create("alpha", "user_a")
            server.fail_cleanup = True
            cleanup_command = [
                sys.executable,
                str(ROOT / "benchmarks/load/campaign.py"),
                "cleanup",
                str(manifest),
                str(output),
            ]
            rejected_cleanup = subprocess.run(cleanup_command, capture_output=True, text=True, timeout=30)
            incomplete = json.loads((output / "campaign.json").read_text())
            report_failed = " · Fail\n" in (output / "report.md").read_text()
            server.fail_cleanup = False
            recovered_cleanup = subprocess.run(cleanup_command, capture_output=True, text=True, timeout=30)
            recovered = json.loads((output / "campaign.json").read_text())
            checks.expect(
                "failed standalone cleanup persists a failing report and supports retry",
                rejected_cleanup.returncode == 1
                and incomplete["status"] == "Fail"
                and incomplete["cleanup"]["remaining"] == 1
                and report_failed
                and recovered_cleanup.returncode == 0
                and recovered["cleanup"]["remaining"] == 0
                and server.conversations == {("alpha", server.unrelated["id"]): server.unrelated},
                incomplete,
            )

            server.fail_tenant = "beta"
            completed, failed, failure_output = invoke({"profiles": ["chat"]}, "failure")
            checks.expect(
                "one tenant's load failure fails the campaign and stops later stages",
                completed.returncode == 1
                and failed.get("status") == "Fail"
                and len(failed.get("stages", [])) == 2
                and failed["stages"][-1]["tenants"]["beta"]["failed"] > 0,
                failed,
            )
            failure_logs = "\n".join(path.read_text() for path in failure_output.glob("*.k6.log"))
            checks.expect(
                "failure diagnostics classify refusals and retain request correlation without response secrets",
                all(
                    stage["tenants"]["beta"]["failure_reasons"].get("database_busy", 0)
                    == stage["tenants"]["beta"]["failed"]
                    for stage in failed["stages"]
                    if "beta" in stage["tenants"]
                )
                and "campaign_request_failed" in failure_logs
                and "load_" in failure_logs
                and "secret-canary" not in failure_logs
                and "alpha:user_a" not in failure_logs,
                failure_logs,
            )
            server.fail_tenant = None

            before = server.requests
            completed, _, _ = invoke({"max_chat_turns": 0}, "budget")
            checks.expect(
                "turn budget is checked before touching the target",
                completed.returncode == 1 and server.requests == before,
                completed.stdout + completed.stderr,
            )

            original = credential.read_text()
            before = server.requests
            payload = {
                "token": "alpha:user_a",
                "tenant": "wrong",
                "user_id": "user_a",
                "scope_key": "tenant:alpha",
                "expires_at": int(time.time()) + 3600,
            }
            credential.write_text(f"print({json.dumps(payload)!r})\n")
            bad, rejected, _ = invoke({"profiles": ["read_path"]}, "wrong-tenant")
            credential.write_text(original)
            checks.expect(
                "wrong-tenant credentials fail before any target request",
                bad.returncode == 1 and rejected.get("status") == "Fail" and server.requests == before,
                rejected,
            )

            manifest.write_text(
                json.dumps({**config, "profiles": ["chat"], "duration_seconds": 60, "max_chat_turns": 2000})
            )
            server.seen.clear()
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "benchmarks/load/campaign.py"),
                    "run",
                    str(manifest),
                    "--results-dir",
                    str(root / "interrupted"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 45
            while not server.seen and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            # A durable PID receipt precedes child execution. This case must
            # interrupt real load, not the launch/exec boundary covered below.
            load_started = bool(server.seen) and child.poll() is None
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
            status = child.wait(timeout=30)
            interrupted = json.loads(next((root / "interrupted").glob("*/campaign.json")).read_text())
            checks.expect(
                "interruption preserves partial evidence and cleans only campaign resources",
                load_started
                and status == 1
                and interrupted["status"] == "Interrupted"
                and interrupted["cleanup"]["remaining"] == 0
                and bool(interrupted["stages"]),
                interrupted,
            )
            # SIGKILL cannot run finally; the durable ledger and verified k6 PID support recovery.
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "benchmarks/load/campaign.py"),
                    "run",
                    str(manifest),
                    "--results-dir",
                    str(root / "killed"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 45
            while (
                not list((root / "killed").glob("*/process.json"))
                and child.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            child.kill()
            child.wait(timeout=10)
            record = next((root / "killed").glob("*/campaign.json"))
            with (record.parent / "resources.jsonl").open("a") as handle:
                handle.write('{"incomplete"')
            cleanup = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "benchmarks/load/campaign.py"),
                    "cleanup",
                    str(manifest),
                    str(record.parent),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            recovered = json.loads(record.read_text())
            checks.expect(
                "cleanup recovers a killed parent and a torn ledger append",
                cleanup.returncode == 0
                and recovered["status"] == "Interrupted"
                and recovered["cleanup"]["remaining"] == 0
                and server.conversations == {("alpha", server.unrelated["id"]): server.unrelated},
                cleanup.stdout + cleanup.stderr + json.dumps(recovered),
            )
    finally:
        server.server.should_exit = True
        server.thread.join(timeout=10)
        server.socket.close()


def check_campaign_launch(checks: Checks) -> None:
    """Kill the parent at the atomic PID-publication boundary, before traffic is permitted."""
    from benchmarks.load.campaign import stop_load

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with tempfile.TemporaryDirectory(prefix=f"agentflow-campaign-{root.name}-") as private:
            ready, executed = root / "ready.json", root / "executed"
            worker = root / "launch.py"
            worker.write_text(
                "import json,os,signal,sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0,{str(ROOT)!r})\n"
                "from benchmarks.load.campaign import start_load\n"
                "original=Path.replace\n"
                "def pause_before_pid_publication(path,target):\n"
                "    if path.name=='process.json.partial' and json.loads(path.read_text())['pid'] is not None:\n"
                f"        Path({str(ready)!r}).write_text(path.read_text())\n"
                "        signal.pause()\n"
                "    return original(path,target)\n"
                "Path.replace=pause_before_pid_publication\n"
                f"command=[sys.executable,'-c',\"from pathlib import Path; Path({str(executed)!r}).touch()\"]\n"
                "with open(os.devnull,'w') as log:\n"
                f"    start_load(command,dict(os.environ),log,Path({str(root)!r}),{private!r})\n"
            )
            parent = subprocess.Popen(
                [sys.executable, str(worker)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            try:
                deadline = time.monotonic() + 15
                while not ready.exists() and parent.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not ready.exists():
                    raise RuntimeError("Launch check did not reach the publication boundary")
                recorded = json.loads(ready.read_text())
                parent.kill()
                parent.wait(timeout=10)

                def child_alive() -> bool:
                    try:
                        process = psutil.Process(recorded["pid"])
                        return (
                            process.create_time() == recorded["created_at"] and process.status() != psutil.STATUS_ZOMBIE
                        )
                    except psutil.NoSuchProcess:
                        return False

                deadline = time.monotonic() + 10
                while child_alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                stopped = not child_alive()
                if not stopped:
                    psutil.Process(recorded["pid"]).kill()
                stop_load(root)
                checks.expect(
                    "killed parent cannot release load before the recovery PID is durable",
                    stopped
                    and not executed.exists()
                    and not Path(private).exists()
                    and not (root / "process.json").exists(),
                    recorded,
                )
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=10)


if __name__ == "__main__":
    checks = Checks()
    check_campaign(checks)
    sys.exit(1 if checks.failed else 0)
