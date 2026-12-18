"""Run the PR check manifest on an isolated merge of origin/main and HEAD."""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tomllib

from preflight_local import LocalRun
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


def run(source: Path, root: Path, output: Path, full: bool) -> int:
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
        checks = list(selected(root, manifest, paths, full))
    if not checks:
        raise ValueError("No checks selected")
    results = []
    failures = []
    result = dict(
        version=1,
        **identity,
        full=full,
        manifest=MANIFEST,
        manifest_sha256=sha256(raw).hexdigest(),
        uv_lock_sha256=sha256((root / "uv.lock").read_bytes()).hexdigest(),
        checks=results,
        coverage=None,
    )
    with LocalRun(root, identity["head_commit"], manifest["setup"]) as local:
        for check in checks:
            name = check["name"]
            print(f"Running {name}", flush=True)
            start = time.monotonic()
            log = output / f"{name}.log"
            with log.open("wb") as stream:
                try:
                    with span("check", name):
                        code = local.execute(check, stream)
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
            if "suites" in check:
                row["suites"] = check["suites"]
            results.append(row)
            if code:
                failures.append(name)
                print(f"Failed {name}, see {log}", file=sys.stderr)
        result["versions"] = local.versions
        if full and local.coverage:
            shutil.copyfile(root / "lcov.info", output / "lcov.info")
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    source = Path.cwd()
    output = source / ".preflight"
    output.mkdir(exist_ok=True)
    for filename in ("result.json", "lcov.info"):
        (output / filename).unlink(missing_ok=True)
    try:
        directory = TemporaryDirectory(prefix="agentflow-")
        try:
            return run(source, Path(directory.name) / "merge", output, args.full)
        finally:
            with span("teardown", "checkout"):
                directory.cleanup()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Preflight stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
