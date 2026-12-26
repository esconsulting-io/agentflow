"""Run the PR check manifest on an isolated merge of origin/main and HEAD."""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import fcntl
from fnmatch import fnmatchcase
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import tomllib

from preflight_capacity import Allocation, capacity
from preflight_local import ChecksImage, LocalRun
import preflight_suites
from preflight_trace import span

BASE = "origin/main"
MANIFEST = "ci/checks.toml"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).rstrip("\n")


def clean(root: Path) -> None:
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Uncommitted changes. Commit your changes before running preflight.")


def checkout(source: Path, root: Path) -> dict:
    clean(source)
    head = git(source, "rev-parse", "HEAD")
    base = git(source, "rev-parse", "--verify", BASE)
    try:
        tree = git(source, "merge-tree", "--write-tree", base, head)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            raise ValueError("Merge conflicts with origin/main. Update the branch and retry.") from exc
        raise
    # A local clone gives Docker a self-contained .git directory. Pin origin/main
    # here too, so a concurrent fetch cannot move the comparison under our feet.
    git(source, "clone", "--quiet", "--local", "--no-checkout", str(source), str(root))
    git(root, "update-ref", "refs/remotes/origin/main", base)
    parents = ["-p", base]
    if head != base:
        parents.extend(["-p", head])
    merge = git(
        root,
        "-c",
        "user.name=Preflight",
        "-c",
        "user.email=local@localhost",
        "commit-tree",
        tree,
        *parents,
        "-m",
        "Local PR merge",
    )
    git(root, "checkout", "--quiet", "--detach", merge)
    return {
        "head_commit": head,
        "head_tree": git(root, "rev-parse", head + "^{tree}"),
        "base_branch": BASE,
        "base_commit": base,
        "merged_tree": tree,
    }


def selected(root: Path, manifest: dict, paths: list[str], full: bool):
    scopes = manifest["scope"]
    guarded = None
    entries = manifest["checks"]
    if not full:
        entries = [*entries, manifest["changed"]]
    for check in entries:
        if check.get("mode") and check["mode"] != ("full" if full else "changed"):
            continue
        scope = check["scope"]
        rule = {} if scope == "always" else scopes[scope]
        if scope == "registered":
            suites = json.loads((root / rule["registry"]).read_text())["suites"]
            ids = [
                s["id"]
                for s in suites
                if s["id"] not in rule["manual"]
                and s["id"].startswith("stack-") == check["stack"]
                and (full or any(fnmatchcase(p, pattern) for p in paths for pattern in s["changePaths"]))
            ]
            if ids:
                yield dict(check, suites=ids)
            continue
        if not full:
            if "include" in rule and not any(fnmatchcase(p, g) for p in paths for g in rule["include"]):
                continue
            if (
                "exclude" in rule
                and 0 < len(paths) < 300
                and all(any(fnmatchcase(p, g) for g in rule["exclude"]) for p in paths)
            ):
                continue
            if "selector" in rule:
                if guarded is None:
                    guarded = subprocess.check_output(rule["selector"].split(), cwd=root, text=True).splitlines()
                if not set(paths).intersection(guarded):
                    continue
        yield check


# Each group owns one writable clone and its services. In particular the Linux
# runner retains the database, worker ports and report files across commands.
COST = {
    "linux": Allocation(4, 24),
    "host": Allocation(1, 6),
    "cold-imports": Allocation(3, 6),
    "types": Allocation(1, 5),
    "slim": Allocation(1, 3),
    "first-chat": Allocation(2, 10),
    "checkout-budget": Allocation(2, 8),
    "package": Allocation(1, 6),
    "wheel": Allocation(2, 8),
    "secrets": Allocation(1, 2),
}
# ``--local`` has the whole machine, so CPU and memory alone would let test groups overlap past this.
PYTEST_WORKERS = 4
HOST_TESTS = ("collect", "release-history")
REQUIRES = {
    "package-install": ("package-build",),
    "package-runtime": ("package-install",),
    "package-source": ("package-install",),
    "package-side-by-side": ("package-install",),
    "schema-drift": ("migrate",),
    "diff-coverage": ("unit", "integration"),
    "shards": ("diff-coverage",),
}


def without(name, checks):
    """The checks that neither are ``name`` nor need its results."""
    dropped = {name}
    while more := {key for key, needs in REQUIRES.items() if key not in dropped and dropped.intersection(needs)}:
        dropped |= more
    return [check for check in checks if check["name"] not in dropped]


def group(check):
    name = check["name"]
    if check.get("runner") in ("linux", "package"):
        return check["runner"]
    if name in ("no-vendors", "health"):
        return "slim"
    if name in ("pyright", "type-contracts"):
        return "types"
    return name if name in COST else "host"


def run_group(key, checks, allocation, root, output, identity, setup, cancelled, image):
    directory = root.parent / f"{root.parent.name}-{key}"
    directory.mkdir()
    work = directory / "merge"
    git(root, "-c", "advice.detachedHead=false", "clone", "--quiet", "--local", str(root), str(work))
    git(work, "update-ref", "refs/remotes/origin/main", identity["base_commit"])
    rows = {}
    with LocalRun(work, identity["head_commit"], setup, allocation, cancelled) as local:
        local.checks_image = image
        local.reports = output / "suites"
        local.collect_profiles = any(c["name"] in ("unit", "integration", "changed") for c in checks)
        for check in checks:
            if cancelled.is_set():
                raise InterruptedError("Preflight cancelled")
            name = check["name"]
            print(f"Running {name}", flush=True)
            start = time.monotonic()
            folder = output / key if "suites" in check else output
            folder.mkdir(exist_ok=True)
            log = folder / f"{name}.log"
            with log.open("wb") as stream:
                try:
                    label = f"{name}/{key}" if "suites" in check else name
                    with span("check", label, cpus=allocation.cpus, gib=allocation.gib) as fields:
                        for required in REQUIRES.get(name, ()):
                            if required not in rows or rows[required]["exit_code"]:
                                raise ValueError(f"Blocked by missing or failed {required}")
                        before = local.cpu_seconds
                        try:
                            code = local.execute(check, stream)
                        finally:
                            fields["host_cpu_seconds"] = round(local.cpu_seconds - before, 3)
                except (OSError, subprocess.CalledProcessError, ValueError) as exc:
                    stream.write(f"{exc}\n".encode())
                    code = exc.returncode if isinstance(exc, subprocess.CalledProcessError) else 1
            row = {
                "name": name,
                "command": check["command"],
                "exit_code": code,
                "duration_seconds": round(time.monotonic() - start, 3),
                "log_sha256": sha256(log.read_bytes()).hexdigest(),
            }
            if "workers" in check and name in local.plans:
                row["workers"], row["partitions"] = local.plans[name]
            if "suites" in check:
                row.update(start=start, end=time.monotonic())
            rows[name] = row
            if code:
                print(f"Failed {name}, see {log}", file=sys.stderr)
        if local.coverage:
            shutil.copyfile(work / "lcov.info", output / "lcov.info")
    return key, rows, local.versions


def pytest_workers(key, allocation, lanes):
    if key == "linux":
        return allocation.workers
    return int(key in lanes or key == "host-tests")


def schedule(checks, root, output, identity, setup, budget, *, fast=False, local=False):
    serial = os.getenv("PREFLIGHT_SERIAL") == "1"
    lanes = preflight_suites.partition(checks, budget, serial)
    pending = {}
    for check in checks:
        if not lanes or "suites" not in check:
            key = group(check)
            if fast and key == "host" and check["ci_job"] == "security":
                key = "security"
            if local and check["name"] in HOST_TESTS:
                key = "host-tests"
            pending.setdefault(key, []).append(check)
    costs = COST.copy()
    if fast:
        costs["security"] = COST["host"]
        # Reserve room for quickstart, typecheck and lint alongside cold imports.
        peers = [costs[key] for key in ("first-chat", "types", "host")]
        cpu = budget.cpus - sum(peer.cpus for peer in peers)
        memory = budget.gib - sum(peer.gib for peer in peers)
        workers = max(1, min(cpu, memory // 2))
        costs["cold-imports"] = Allocation(workers, workers * 2)
        # Schema drift needs no pytest workers. Match the wheel probe's
        # CARGO_BUILD_JOBS so BuildKit can reuse its SugarBun build stage.
        costs["linux"] = COST["wheel"]
    if local:
        costs["host-tests"] = COST["host"]
    pending.update(lanes)
    if local and "linux" in pending:
        # The longest group. It would otherwise wait behind every smaller one.
        pending = {"linux": pending.pop("linux"), **pending}
    testing = {}
    parts = {}
    running = {}
    completed = {}
    cancelled = Event()
    with ChecksImage() as image, ThreadPoolExecutor(max_workers=min(len(pending), budget.cpus)) as pool:
        try:
            while pending or running:
                cpu = budget.cpus - sum(a.cpus for a in running.values())
                memory = budget.gib - sum(a.gib for a in running.values())
                for key in list(pending):
                    cost = preflight_suites.cost(key) if key in lanes else costs[key]
                    allocation = Allocation(min(cost.cpus, budget.cpus), min(cost.gib, budget.gib))
                    if allocation.cpus > cpu or allocation.gib > memory or (serial and running):
                        continue
                    workers = pytest_workers(key, allocation, lanes)
                    if local and workers and sum(testing.values()) + workers > PYTEST_WORKERS:
                        continue
                    future = pool.submit(
                        run_group, key, pending.pop(key), allocation, root, output, identity, setup, cancelled, image
                    )
                    running[future] = allocation
                    testing[future] = workers
                    cpu -= allocation.cpus
                    memory -= allocation.gib
                # A signal that lands just before this blocks is only noted. Wake up so Python can raise it.
                done, _ = wait(running, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    del running[future], testing[future]
                    key, rows, versions = future.result()
                    for name, row in rows.items():
                        completed[name] = row, versions
                        if "start" in row:
                            parts.setdefault(name, {})[key] = row
        except BaseException:
            cancelled.set()
            raise
    for check in checks:
        if "suites" in check:
            name = check["name"]
            row = preflight_suites.combine(check, sorted(parts[name].items()), output)
            completed[name] = row, completed[name][1]
    ordered = [completed[c["name"]] for c in checks]
    versions = ordered[0][1].copy()
    for _, values in ordered:
        if values["postgres"]:
            versions.update(values)
        elif not versions["redis"]:
            versions["redis"] = values["redis"]
    return [row for row, _ in ordered], versions


def fast_jobs(root: Path, manifest: dict) -> dict[str, list[dict]]:
    policy = json.loads((root / ".bugspray/preflight.json").read_text())
    jobs = {}
    for workflow, mapping in manifest["fast"].items():
        for job, name in mapping.items():
            steps = [c for c in manifest["checks"] if c["workflow"] == workflow and c["ci_job"] == job]
            if not steps or name in jobs:
                raise ValueError(f"Missing steps or duplicate receipt name for {name}")
            jobs[name] = steps
    if sorted(jobs) != sorted(policy["eligibleChecks"]) or policy["manifestPath"] != MANIFEST:
        raise ValueError("Fast jobs disagree with Bugspray policy")
    return {name: jobs[name] for name in policy["eligibleChecks"]}


def job_results(jobs, results, output):
    rows = {row["name"]: row for row in results}
    for name, steps in jobs.items():
        members = [rows[step["name"]] for step in steps]
        digest = sha256()
        for row in members:
            digest.update((output / (row["name"] + ".log")).read_bytes())
        yield {
            "name": name,
            "command": "\n".join(row["command"] for row in members),
            "exit_code": next((row["exit_code"] for row in members if row["exit_code"]), 0),
            "duration_seconds": round(sum(row["duration_seconds"] for row in members), 3),
            "log_sha256": digest.hexdigest(),
        }


def run(source: Path, root: Path, output: Path, mode: str) -> int:
    full, fast, local = (mode == name for name in ("full", "fast", "local"))
    with span("checkout"):
        identity = checkout(source, root)
    raw = (root / MANIFEST).read_bytes()
    manifest = tomllib.loads(raw.decode())
    if manifest["version"] != 1:
        raise ValueError("Unsupported manifest version")
    names = [entry["name"] for entry in manifest["checks"]]
    if "changed" in manifest:
        names.append(manifest["changed"]["name"])
    if not names or len(set(names)) != len(names) or not all(name.replace("-", "").isalnum() for name in names):
        raise ValueError("Expected a nonempty manifest with unique check names")
    paths = git(root, "diff", "--name-only", "-z", BASE, "HEAD").split("\0")[:-1]
    with span("selection"):
        jobs = fast_jobs(root, manifest) if fast else {}
        if fast:
            checks = [step for steps in jobs.values() for step in steps]
        else:
            checks = list(selected(root, manifest, paths, full or local))
        if local:
            everything, checks = checks, without("integration", checks)
            left = ", ".join(check["name"] for check in everything if check not in checks)
            print(f"Left to hosted CI: {left}", flush=True)
    if not checks:
        raise ValueError("No checks selected")
    result = dict(
        version=1,
        **identity,
        full=full,
        manifest=MANIFEST,
        manifest_sha256=sha256(raw).hexdigest(),
        uv_lock_sha256=sha256((root / "uv.lock").read_bytes()).hexdigest(),
        coverage=None,
    )
    with capacity(exclusive=fast or local) as budget:
        results, result["versions"] = schedule(
            checks, root, output, identity, manifest["setup"], budget, fast=fast, local=local
        )
    if fast:
        results = list(job_results(jobs, results, output))
    result["checks"] = results
    failures = [row["name"] for row in results if row["exit_code"]]
    if full and (output / "lcov.info").is_file():
        result["coverage"] = ".preflight/lcov.info"
    clean(source)
    if (
        git(source, "rev-parse", "HEAD") != identity["head_commit"]
        or git(source, "rev-parse", BASE) != identity["base_commit"]
    ):
        raise ValueError("HEAD or origin/main changed during preflight. Run again.")
    if failures:
        print("Failed checks: " + ", ".join(failures), file=sys.stderr)
    result["passed"] = not failures
    with span("publication"):
        publish(output, result)
    return int(bool(failures))


def publish(output, result):
    pending = output / "result.tmp"
    pending.write_text(json.dumps(result, indent=2) + "\n")
    pending.replace(output / "result.json")


def main() -> int:
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true")
    mode.add_argument("--full", action="store_true")
    mode.add_argument("--local", action="store_true", help="every PR check except those that need the database tests")
    args = parser.parse_args()
    source = Path.cwd()
    output = source / ".preflight"
    output.mkdir(exist_ok=True)
    with (output / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Preflight is already running in this checkout.", file=sys.stderr)
            return 1
        mode = next((name for name in ("full", "fast", "local") if getattr(args, name)), "changed")
        return run_locked(source, output, mode)


def run_locked(source, output, mode):
    for filename in ("result.json", "lcov.info", "result.tmp", "spans.jsonl"):
        (output / filename).unlink(missing_ok=True)
    if (output / "suites").exists():
        shutil.rmtree(output / "suites")
    try:
        directory = TemporaryDirectory(prefix="agentflow-")
        try:
            return run(source, Path(directory.name) / "merge", output, mode)
        finally:
            with span("teardown", "checkout"):
                directory.cleanup()
    except (KeyboardInterrupt, OSError, ValueError, subprocess.CalledProcessError) as exc:
        (output / "result.json").unlink(missing_ok=True)
        print(f"Preflight stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
