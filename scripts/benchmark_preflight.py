"""Replay pinned PR diffs with isolated uv and BuildKit caches. See ci/README.md."""

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import uuid

import psutil

ROOT = Path(__file__).resolve().parents[1]
CASES = {
    "python": "b58c9f56494e4dbf0bf8f497f0151a6ee457dec2",
    "docs": "5d36db51e57d303801f0a18f89c6c078415f3153",
    "guarded": "5d36db51e57d303801f0a18f89c6c078415f3153",
    "suite": "eb8fc66f55629ae3e01356b87eafb2c7af011d9a",
    "migration": "5a20354f8b252b4da0e08c3286f46b908eb7e787",
}


def read(*args):
    return subprocess.check_output(args, text=True).strip()


def host():
    cpu = platform.processor()
    if platform.system() == "Linux":
        cpu = read("lscpu", "-J")
        cpu = next((r["data"] for r in json.loads(cpu)["lscpu"] if r["field"] == "Model name:"), platform.machine())
    elif platform.system() == "Darwin":
        cpu = read("sysctl", "-n", "machdep.cpu.brand_string")
    docker = read("docker", "info", "--format", "{{.ServerVersion}} {{.NCPU}} {{.MemTotal}}").split()
    return {
        "system": platform.platform(),
        "cpu": cpu,
        "cores": psutil.cpu_count(False),
        "threads": psutil.cpu_count(),
        "ram": psutil.virtual_memory().total,
        "docker_version": docker[0],
        "docker_cpus": int(docker[1]),
        "docker_ram": int(docker[2]),
    }


def sample(stop, rows):
    while True:
        disk = psutil.disk_io_counters()
        cpu = psutil.cpu_times()
        rows.append(
            {
                "t": time.monotonic(),
                "used": psutil.virtual_memory().total - psutil.virtual_memory().available,
                "cpu": cpu.user + cpu.system,
                "read": disk.read_bytes,
                "write": disk.write_bytes,
            }
        )
        if stop.wait(1):
            break


def measure(command, repo, env):
    rows = []
    stop = threading.Event()
    thread = threading.Thread(target=sample, args=(stop, rows), daemon=True)
    with subprocess.Popen(
        [
            "docker",
            "events",
            "--filter",
            "type=container",
            "--filter",
            "event=oom",
            "--filter",
            "event=kill",
            "--format",
            "{{.Action}}",
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as monitor:
        thread.start()
        since = time.time()
        start = time.monotonic()
        try:
            code = subprocess.run(command, cwd=repo, env=env).returncode
        finally:
            end = time.monotonic()
            stop.set()
            monitor.terminate()
            events = monitor.communicate()[0].splitlines()
            thread.join()
    return {
        "start": start,
        "end": end,
        "seconds": end - start,
        "utc": datetime.fromtimestamp(since, UTC).isoformat(),
        "exit_code": code,
        "host_samples": rows,
        "peak_used": max(r["used"] for r in rows),
        "docker_events": dict(Counter(events)) if monitor.returncode in (0, -15, 143) else None,
    }


def summarize(folder, run):
    trace = folder / "spans.jsonl"
    spans = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    run["spans"] = spans
    for check in spans:
        if check["phase"] == "check":
            overhead = sum(
                s["end"] - s["start"]
                for s in spans
                if s["phase"] in ("setup", "reports", "teardown")
                and s.get("check") == check["name"]
                and check["start"] <= s["start"] <= s["end"] <= check["end"]
            )
            check["execution"] = check["end"] - check["start"] - overhead
    totals = {k: Counter() for k in ("phases", "modules", "fixtures")}
    for path in (folder / "profiles").glob("*.json"):
        for key, values in json.loads(path.read_text()).items():
            totals[key].update(values)
    run["pytest"] = {k: dict(v.most_common(15)) for k, v in totals.items()}
    result = folder / "result.json"
    if result.exists():
        data = json.loads(result.read_text())
        run.update(
            {k: data[k] for k in ("head_commit", "base_commit", "merged_tree", "manifest_sha256", "uv_lock_sha256")}
        )
        run["failed"] = [r["name"] for r in data["checks"] if r["exit_code"]]


def report(output):
    trees = {}
    failed = False
    print("mode case cache | wall setup reports teardown | peak host GiB | longest checks (execution seconds)")
    for path in sorted(output.glob("*.json")):
        if path.name == "host.json":
            continue
        run = json.loads(path.read_text())
        key = run["case"]
        identity = (run.get("base_commit"), run.get("merged_tree"))
        if trees.setdefault(key, identity) != identity or None in identity:
            print(f"{key}: missing or inconsistent base/tree, exclude from comparison")
            failed = True
        phases = Counter()
        checks = {}
        for row in run["spans"]:
            phases[row["phase"]] += row["end"] - row["start"]
            if row["phase"] == "check":
                checks[row["name"]] = row["execution"]
        top = sorted(checks, key=checks.get, reverse=True)[:5]
        print(
            run["mode"],
            key,
            run["cache"],
            "|",
            round(run["seconds"], 1),
            *(round(phases[k], 1) for k in ("setup", "reports", "teardown")),
            "|",
            round(run["peak_used"] / 2**30, 2),
            "|",
            *(f"{k}={checks[k]:.1f}" for k in top),
        )
        if run["exit_code"]:
            print("Incomplete or failed:", run.get("failed"))
            failed = True
    return int(failed or not trees)


def prepare(repo, case):
    sha = CASES[case]
    git = ["git", "-C", str(repo)]
    base = read(*git, "rev-parse", sha + "^")
    read(*git, "update-ref", "refs/remotes/origin/main", base)
    read(*git, "checkout", "-q", "--detach", sha)
    if case == "docs":
        # Isolate the real documentation hunk of #3313, retaining its original base.
        read(*git, "restore", "--staged", "--worktree", "--source", base, ".")
        read(*git, "checkout", "-q", sha, "--", "docs/configuration-reference.md")
        tree = read(*git, "write-tree")
        read(
            *git,
            "checkout",
            "-q",
            "--detach",
            read(
                *git,
                "-c",
                "user.name=Benchmark",
                "-c",
                "user.email=local@localhost",
                "commit-tree",
                tree,
                "-p",
                base,
                "-m",
                "Documentation from #3313",
            ),
        )


@contextmanager
def builder():
    name = "preflight-" + uuid.uuid4().hex
    read(
        "docker",
        "buildx",
        "create",
        "--name",
        name,
        "--driver",
        "docker-container",
        "--driver-opt",
        "default-load=true",
    )
    try:
        yield name
    finally:
        read("docker", "buildx", "rm", name)


def replay(output, cases, mode):
    with TemporaryDirectory() as tmp, builder() as name:
        repo = Path(tmp) / "source"
        read("git", "clone", "--quiet", "--local", "--no-checkout", str(ROOT), str(repo))
        env = dict(os.environ, PREFLIGHT_PROFILE="1", UV_CACHE_DIR=str(Path(tmp) / "uv"), BUILDX_BUILDER=name)
        command = [
            "make",
            "-f",
            str(ROOT / "Makefile"),
            "preflight",
            f"PREFLIGHT_SCRIPT={ROOT}/scripts/preflight.py",
            f"FULL={int(mode == 'full')}",
        ]
        for index, case in enumerate([*cases, cases[-1]]):
            cache = "fresh" if index == 0 else "repeat" if index == len(cases) else "warm"
            print(mode, case, cache, flush=True)
            # This repo only supplies Git inputs. preflight.checkout clones into a new
            # temporary directory even when replaying the same head and base.
            if cache != "repeat":
                prepare(repo, case)
            folder = repo / ".preflight"
            if folder.exists():
                shutil.rmtree(folder)
            run = measure(command, repo, env)
            run.update(mode=mode, case=case, cache=cache)
            summarize(folder, run)
            path = output / f"{mode}-{case}-{cache}.json"
            path.write_text(json.dumps(run, indent=2) + "\n")
            print(path, run["seconds"], run.get("failed"), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--modes", nargs="+", choices=["changed", "full"], default=["changed", "full"])
    parser.add_argument("--summary", type=Path, help="Summarize a saved benchmark directory without running checks")
    args = parser.parse_args()
    if args.summary:
        return report(args.summary)
    output = ROOT / ".scratch" / datetime.now(UTC).strftime("preflight-%Y%m%d-%H%M%S")
    output.mkdir(parents=True)
    (output / "host.json").write_text(json.dumps(host(), indent=2) + "\n")
    if len(set(args.cases)) != len(args.cases) or len(set(args.modes)) != len(args.modes):
        parser.error("Select each case and mode only once")
    for mode in args.modes:
        replay(output, args.cases, mode)
    return report(output)


if __name__ == "__main__":
    raise SystemExit(main())
