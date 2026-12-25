#!/usr/bin/env python3
"""Run the load profiles in a throwaway tenant on an already-running AgentFlow, then remove it.

    AUTH_TOKEN_COMMAND='./mint-token "$LOAD_TENANT"' \\
      uv run python benchmarks/load/tenant.py run --base-url https://<host> --environment loadtest

One run owns exactly one tenant, named ``<prefix>_<run id>``, and nothing else:

1. The tenant and run are written to an ownership ledger before anything is created.
2. The tenant is provisioned through AgentFlow's own provisioning endpoint, then
   seeded through the API with a known dataset.
3. The profiles run against it with normal authentication.
4. Load is stopped, outstanding turns are cancelled and given time to settle.
5. The tenant is deprovisioned through AgentFlow's own endpoint, which drops its
   database and bucket, and the run fails unless the server then reports the
   tenant database gone.

Write cycles still delete what they create, as a client would. Tenant teardown
is the guarantee behind that: it removes seeded data, chat conversations,
changed settings, and whatever an interrupted cycle left behind.

Teardown runs after a failed or interrupted run as well. If the process is
killed outright, the ledger still names the tenant:

    uv run python benchmarks/load/tenant.py teardown --all

``teardown`` can be repeated; it succeeds once the tenant is verifiably gone.

Authentication is a bearer token for the throwaway tenant, because a token
carries its tenant. ``AUTH_TOKEN_COMMAND`` is run with ``LOAD_TENANT`` set and
must print a scoped machine-operator token for that tenant; the harness knows
nothing about the identity provider. ``--dev-bypass`` uses the ``x-agentflow-tenant``
header instead and only works against a local development server.
"""

import argparse
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, cast

import httpx

LOAD_DIR = Path(__file__).resolve().parent
REPO_ROOT = LOAD_DIR.parent.parent
sys.path.insert(0, str(REPO_ROOT))

from benchmarks.load.run import DEFAULT_RESULTS_DIR, new_run_id  # noqa: E402

TENANT_NAME = re.compile(r"[a-z][a-z0-9_]{2,62}")
TORN_DOWN = "torn_down"
TEARDOWN_API, TEARDOWN_DATABASE = "api", "database"
# k6 gives in-flight iterations 30 seconds to finish once it is told to stop.
CHILD_STOP_SECONDS = 45
PROVISION_TIMEOUT_SECONDS = 600


class Ledger:
    """One file per owned tenant, written before the tenant exists."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path(self, tenant: str) -> Path:
        return self.directory / f"{tenant}.json"

    def read(self, tenant: str) -> dict[str, Any]:
        return json.loads(self.path(tenant).read_text())

    def write(self, entry: dict[str, Any], state: str, **details: Any) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entry.update(details, state=state, updated_at=now)
        entry.setdefault("history", []).append({"state": state, "at": now})
        self.directory.mkdir(parents=True, exist_ok=True)
        # Replaced in one step: a run killed mid-write must not leave an unreadable record of what it owns.
        path = self.path(entry["tenant"])
        partial = path.with_suffix(".partial")
        partial.write_text(json.dumps(entry, indent=2) + "\n")
        os.replace(partial, path)

    def pending(self) -> list[dict[str, Any]]:
        entries = [json.loads(path.read_text()) for path in sorted(self.directory.glob("*.json"))]
        return [entry for entry in entries if entry["state"] != TORN_DOWN]


def bearer_token(tenant: str) -> str | None:
    command = os.getenv("AUTH_TOKEN_COMMAND")
    if command:
        # Operator-owned shell program; tenant data is passed only through the environment.
        completed = subprocess.run(  # nosec B602
            command, shell=True, env={**os.environ, "LOAD_TENANT": tenant}, capture_output=True, text=True, check=True
        )
        return completed.stdout.strip()
    return os.getenv("AUTH_TOKEN")


def client_for(entry: dict[str, Any]) -> httpx.Client:
    tenant = entry["tenant"]
    if entry["dev_bypass"]:
        headers = {"x-agentflow-tenant": tenant}
    else:
        token = bearer_token(tenant)
        if not token:
            raise SystemExit(
                "Set AUTH_TOKEN_COMMAND or AUTH_TOKEN to the throwaway tenant machine token, or pass --dev-bypass"
            )
        headers = {"Authorization": f"Bearer {token}"}
    return httpx.Client(base_url=entry["base_url"], headers=headers, timeout=PROVISION_TIMEOUT_SECONDS)


def database_exists(client: httpx.Client, tenant: str) -> bool:
    response = client.get(f"/api/v1/tenants/{tenant}/provisioning-status")
    response.raise_for_status()
    return response.json()["database_exists"]


def provision(client: httpx.Client, entry: dict[str, Any], ledger: Ledger) -> None:
    tenant = entry["tenant"]
    if database_exists(client, tenant):
        # The name is unique to this run, so an existing database belongs to someone else.
        raise SystemExit(f"Tenant {tenant} already exists; refusing to adopt a tenant this run did not create")
    # Recorded first: from here on the tenant may exist, whatever happens to this request.
    ledger.write(entry, "provisioning")
    response = client.post(
        f"/internal/tenants/{tenant}/provision",
        json={"provision_s3_bucket": entry["teardown"] == TEARDOWN_API},
        headers={"Prefer": "respond-async"},
    )
    response.raise_for_status()
    outcome = response.json()
    if response.status_code == 202:
        operation_id = outcome["operation_id"]
        ledger.write(entry, "provisioning", operation_id=operation_id)
        deadline = time.monotonic() + PROVISION_TIMEOUT_SECONDS
        while True:
            status_response = client.get(f"/internal/tenants/{tenant}/provision-operation", timeout=10)
            status_response.raise_for_status()
            current = status_response.json()
            if current["operation_id"] != operation_id:
                raise SystemExit("Provisioning operation was superseded; reconcile the tenant ledger")
            if current["status"] == "failed":
                raise SystemExit(f"Provisioning {tenant} failed: {current['error_code']}")
            if current["status"] == "completed":
                outcome = current["result"]
                break
            if time.monotonic() >= deadline:
                raise SystemExit("Provisioning remains durable and pending; inspect its operation before cleanup")
            time.sleep(1)
    if outcome["errors"] or not outcome["database_created"]:
        raise SystemExit(f"Provisioning {tenant} did not complete: {outcome}")
    ledger.write(entry, "provisioned", s3_bucket=outcome["s3_bucket"])


def drain(client: httpx.Client, entry: dict[str, Any], *, seconds: float) -> None:
    """Cancel what the load left running and let end-of-turn writes finish before the database goes."""
    identities: list[dict[str, str]] = [{}]
    if entry["dev_bypass"]:
        identities += [{"x-agentflow-user-id": f"loadtest|user-{index}"} for index in range(entry["chat_users"])]
    cancelled = 0
    for headers in identities:
        response = client.post("/api/v1/cancel/all", headers=headers)
        if response.is_success:
            cancelled += len(response.json().get("cancelled_calls", []))
    print(f"Drain: cancelled {cancelled} outstanding calls, waiting {seconds:g}s for them to settle")
    time.sleep(seconds)


def stop_recorded_load(entry: dict[str, Any]) -> None:
    """Stop a load process that outlived the run that started it (the run was killed outright)."""
    pid = entry.get("load_pid")
    if pid is None:
        return
    try:
        os.killpg(pid, signal.SIGINT)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + CHILD_STOP_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.5)
    os.killpg(pid, signal.SIGKILL)


def teardown(entry: dict[str, Any], ledger: Ledger) -> bool:
    """Stop any load still running, remove the tenant and verify it is gone. Safe to repeat."""
    tenant = entry["tenant"]
    stop_recorded_load(entry)
    with client_for(entry) as client:
        if entry["teardown"] == TEARDOWN_DATABASE:
            # For local servers without object storage: the deprovisioning endpoint always
            # deletes the tenant bucket first and cannot run without storage credentials.
            from agentflow_core.scripts.cleanup_tenant import drop_tenant_database

            drop_tenant_database(tenant, env={"DATABASE_URL": entry["database_url"]})
        else:
            response = client.request(
                "DELETE", f"/internal/tenants/{tenant}", json={"confirm_tenant": tenant, "force": True}
            )
            # 404 means neither the database nor the bucket exists any more.
            if response.status_code != httpx.codes.NOT_FOUND:
                response.raise_for_status()
        gone = not database_exists(client, tenant)
    ledger.write(entry, TORN_DOWN if gone else "teardown_failed")
    print(f"Teardown of {tenant}: {'verified, the tenant database is gone' if gone else 'FAILED, it still exists'}")
    return gone


def stop_child(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    # The child runs in its own session, so this reaches run.py and k6 together.
    os.killpg(child.pid, signal.SIGINT)
    try:
        child.wait(timeout=CHILD_STOP_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def interrupted(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt


def command_run(args: argparse.Namespace) -> int:
    run_id = args.run_id or new_run_id()
    tenant = f"{args.tenant_prefix}_{re.sub(r'[^a-z0-9]', '', run_id)}"
    if not TENANT_NAME.fullmatch(tenant):
        raise SystemExit(f"{tenant!r} is not a usable tenant name")
    if args.teardown == TEARDOWN_DATABASE and not args.database_url:
        raise SystemExit("--teardown database needs --database-url or DATABASE_URL")
    ledger = Ledger(args.results_dir / "tenants")
    entry: dict[str, Any] = {
        "tenant": tenant,
        "run_id": run_id,
        "base_url": args.base_url,
        "environment": args.environment,
        "dev_bypass": args.dev_bypass,
        "teardown": args.teardown,
        "database_url": args.database_url if args.teardown == TEARDOWN_DATABASE else None,
        "chat_users": args.chat_users,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    ledger.write(entry, "planned")
    print(f"Run {run_id} owns tenant {tenant} (ledger: {ledger.path(tenant)})")

    signal.signal(signal.SIGTERM, interrupted)
    status = 0
    child: subprocess.Popen | None = None
    environment = dict(os.environ)
    try:
        with client_for(entry) as client:
            provision(client, entry, ledger)
            token = client.headers.get("Authorization", "").removeprefix("Bearer ")
        if token:
            environment["AUTH_TOKEN"] = token
        manifest = args.results_dir / "datasets" / f"{tenant}.json"
        tenant_header = ["--tenant", tenant] if args.dev_bypass else []
        subprocess.run(
            [
                sys.executable,
                str(LOAD_DIR / "seed.py"),
                "--api-only",
                "--base-url",
                args.base_url,
                "--conversations",
                str(args.conversations),
                "--manifest",
                str(manifest),
                *tenant_header,
            ],
            env=environment,
            check=True,
        )
        ledger.write(entry, "seeded")
        for profile in args.profiles.split():
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(LOAD_DIR / "run.py"),
                    "run",
                    "--profile",
                    profile,
                    "--latency-only",
                    "--base-url",
                    args.base_url,
                    "--environment",
                    args.environment,
                    "--run-id",
                    run_id,
                    "--results-dir",
                    str(args.results_dir),
                    "--dataset",
                    str(manifest),
                    "--chat-users",
                    str(args.chat_users),
                    *tenant_header,
                    *args.run_arguments,
                ],
                env=environment,
                start_new_session=True,
            )
            # The process group is recorded so a later `teardown` can stop load this run no longer can.
            ledger.write(entry, "running", load_pid=child.pid, profile=profile)
            status = child.wait() or status
        ledger.write(entry, "load_finished", load_pid=None, profiles_exit_status=status)
    except KeyboardInterrupt:
        print("\nInterrupted: stopping load, then tearing the tenant down", file=sys.stderr)
        status = 130
    except (subprocess.CalledProcessError, httpx.HTTPError) as error:
        print(f"Run failed before the profiles finished: {error}", file=sys.stderr)
        status = 1
    finally:
        # Teardown must not be skipped by a second Ctrl-C while it is under way.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if child is not None:
            stop_child(child)
        if args.keep_tenant:
            print(f"Keeping {tenant}; remove it with: tenant.py teardown --tenant {tenant}")
        elif entry["state"] != "planned":
            with client_for(entry) as client:
                drain(client, entry, seconds=args.drain_seconds)
            if not teardown(entry, ledger):
                status = status or 1
        else:
            ledger.write(entry, TORN_DOWN)
    return status


def command_teardown(args: argparse.Namespace) -> int:
    ledger = Ledger(args.results_dir / "tenants")
    entries = ledger.pending() if args.all else [ledger.read(args.tenant)]
    if not entries:
        print("No tenant in the ledger is waiting for teardown")
    # Every tenant is attempted, even after one fails.
    removed = [teardown(entry, ledger) for entry in entries]
    return 0 if all(removed) else 1


def command_list(args: argparse.Namespace) -> int:
    ledger = Ledger(args.results_dir / "tenants")
    for path in sorted(ledger.directory.glob("*.json")):
        entry = json.loads(path.read_text())
        print(f"{entry['tenant']}  {entry['state']}  {entry['base_url']}  run {entry['run_id']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Provision a throwaway tenant, run the profiles, tear it down")
    run.add_argument("--base-url", required=True)
    run.add_argument("--environment", required=True, help="Name of the environment under test")
    run.add_argument("--profiles", default="read_path write_path chat", help="Space-separated profiles, in order")
    run.add_argument("--tenant-prefix", default="loadtest")
    run.add_argument("--run-id", help="Generated by default")
    run.add_argument("--conversations", type=int, default=200, help="Conversations in the seeded dataset")
    run.add_argument("--chat-users", type=int, default=50, help="Dev-bypass users the chat profile spreads over")
    run.add_argument("--drain-seconds", type=float, default=10, help="Settle time after load stops")
    run.add_argument("--dev-bypass", action="store_true", help="Local development server: x-agentflow-tenant header")
    run.add_argument(
        "--teardown",
        choices=(TEARDOWN_API, TEARDOWN_DATABASE),
        default=TEARDOWN_API,
        help="api: AgentFlow's deprovisioning endpoint (database and bucket). database: drop the tenant database "
        "directly, for a local server with no object storage",
    )
    run.add_argument("--database-url", default=os.getenv("DATABASE_URL"), help="For --teardown database")
    run.add_argument("--keep-tenant", action="store_true", help="Leave the tenant in place for inspection")
    run.add_argument("run_arguments", nargs="*", help="After --: passed to every `run.py run` call")
    run.set_defaults(handler=command_run)

    teardown_parser = commands.add_parser("teardown", help="Remove tenants an earlier run left behind")
    which = teardown_parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--tenant")
    which.add_argument("--all", action="store_true", help="Every tenant in the ledger not yet torn down")
    teardown_parser.set_defaults(handler=command_teardown)

    listing = commands.add_parser("list", help="Show the ownership ledger")
    listing.set_defaults(handler=command_list)

    args = parser.parse_args()
    # Child processes write to the same stream; unbuffered keeps the lines in order.
    # typeshed types sys.stdout as TextIO; at process start it is the interpreter's TextIOWrapper.
    cast(io.TextIOWrapper, sys.stdout).reconfigure(line_buffering=True)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
