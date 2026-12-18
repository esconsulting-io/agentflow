"""Partition selected IDs only. Each lane owns a disposable Linux project."""

from hashlib import sha256
import json
import math
import re
from xml.etree import ElementTree

from preflight_capacity import Allocation

LANE = Allocation(2, 10)
TENANT = Allocation(1, 7)
# Rounded local wall seconds. These only affect placement, never eligibility.
WEIGHTS = {
    "knowledge-bases": 160,
    "tools-mcp": 150,
    "tenancy-admin": 100,
    "conversations-goals": 90,
    "files-artifacts": 60,
}


def cost(key):
    return TENANT if key == "registered-tenant" else LANE


def partition(checks, budget, serial):
    registered = [check for check in checks if "suites" in check]
    if not registered:
        return {}
    ids = [suite for check in registered for suite in check["suites"]]
    if len(ids) != len(set(ids)) or any(
        not re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", suite) or suite == "live-e2e" for suite in ids
    ):
        raise ValueError("Expected distinct, automatic suite IDs")
    count = min(2, budget.cpus // LANE.cpus, budget.gib // LANE.gib, max(len(c["suites"]) for c in registered))
    if serial or count < 2:
        return {}
    lanes = {f"registered-{i}": [] for i in range(count)}
    for check in registered:
        ids = check["suites"]
        if check.get("stack"):
            for index, lane in enumerate(lanes.values()):
                if index < len(ids):
                    lane.append(dict(check, suites=ids[index::count]))
    # A tenant-only runner fits beside the main Linux job on a 5 CPU / 27 GiB
    # worktree. It needs no API, worker, scripted provider or object storage.
    for check in registered:
        if check.get("stack"):
            continue
        ids = check["suites"]
        if (
            len(ids) > count
            and budget.cpus >= count * LANE.cpus + TENANT.cpus
            and budget.gib >= count * LANE.gib + TENANT.gib
        ):
            lanes["registered-tenant"] = []
        load = {key: 180 if lane else 0 for key, lane in lanes.items()}
        assigned = {}
        for suite in sorted(ids, key=lambda s: -WEIGHTS.get(s, 50)):
            key = min(load, key=load.__getitem__)
            assigned[suite] = key
            load[key] += WEIGHTS.get(suite, 50)
        for key, lane in lanes.items():
            if subset := [suite for suite in ids if assigned[suite] == key]:
                lane.append(dict(check, suites=subset))
    lanes = {key: lane for key, lane in lanes.items() if lane}
    return lanes


def result(directory, suite):
    folder = directory / suite
    try:
        if not (folder / "run.log").stat().st_size:
            raise ValueError("empty log")
        status, start, end = (folder / "status").read_text().split()
        seconds = float(end) - float(start)
        phases = json.loads((folder / "phases.json").read_text())
        if not isinstance(phases, dict) or set(phases) != {"setup", "call", "teardown"}:
            raise ValueError("missing pytest phase")
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in [seconds, *phases.values()]):
            raise ValueError("invalid suite duration")
        root = ElementTree.parse(folder / "pytest-junit.xml").getroot()
        if root.find(".//testcase") is None:
            raise ValueError("empty JUnit")
        failed = root.find(".//failure") is not None or root.find(".//error") is not None
        return {"exit_code": int(status) or int(failed), "seconds": phases, "duration_seconds": round(seconds, 3)}
    except (OSError, ValueError, ElementTree.ParseError) as exc:
        return {"exit_code": 1, "error": str(exc)}


def combine(check, parts, output):
    name = check["name"]
    log = output / f"{name}.log"
    with log.open("wb") as stream:
        for lane, _row in parts:
            stream.write(f"=== {lane} ===\n".encode())
            stream.write((output / lane / f"{name}.log").read_bytes())
    results = {suite: result(output / "suites", suite) for suite in check["suites"]}
    return {
        "name": name,
        "command": check["command"],
        "suites": check["suites"],
        "suite_results": results,
        "exit_code": int(any(row["exit_code"] for _, row in parts) or any(r["exit_code"] for r in results.values())),
        "duration_seconds": round(max(row["end"] for _, row in parts) - min(row["start"] for _, row in parts), 3),
        "log_sha256": sha256(log.read_bytes()).hexdigest(),
    }
