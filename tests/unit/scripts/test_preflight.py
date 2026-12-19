"""Operator-visible preflight results on two diverged local branches."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ET

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER = REPO_ROOT / "scripts/preflight.py"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def diverged_repo(tmp_path: Path, tmp_path_factory, monkeypatch) -> Path:
    # Synthetic checks must never queue behind real preflight runs on the host.
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "Example")
    git(tmp_path, "config", "user.email", "example@localhost")
    (tmp_path / ".gitignore").write_text(".preflight/\n")
    (tmp_path / "uv.lock").write_text("old")
    (tmp_path / "ci").mkdir()
    (tmp_path / "ci/checks.toml").write_text(
        """version = 1
setup = []
[scope]
[[checks]]
name = "lock"
scope = "always"
command = "cat uv.lock feature"
"""
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Base")
    git(tmp_path, "branch", "pr")
    (tmp_path / "uv.lock").write_text("new")
    git(tmp_path, "commit", "-qam", "Advance main")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(tmp_path, "switch", "-q", "pr")
    (tmp_path / "feature").write_text("feature")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Change on PR")
    return tmp_path


def run(diverged_repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(RUNNER), "--full"], cwd=diverged_repo, capture_output=True, text=True)


def test_result_describes_the_files_actually_executed_on_the_merge(diverged_repo):
    process = run(diverged_repo)
    assert process.returncode == 0, process.stderr
    result = json.loads((diverged_repo / ".preflight/result.json").read_text())
    assert result["passed"] is True
    assert result["merged_tree"] == git(diverged_repo, "merge-tree", "--write-tree", "origin/main", "HEAD")
    assert result["head_tree"] == git(diverged_repo, "rev-parse", "HEAD^{tree}")
    assert result["uv_lock_sha256"] == sha256(b"new").hexdigest()
    assert result["manifest_sha256"] == sha256((diverged_repo / "ci/checks.toml").read_bytes()).hexdigest()
    assert result["checks"][0]["log_sha256"] == sha256(b"newfeature").hexdigest()
    assert (diverged_repo / "uv.lock").read_text() == "old"


def test_dirty_tree_invalidates_previous_success(diverged_repo):
    path = diverged_repo / ".preflight/result.json"
    path.parent.mkdir()
    path.write_text('{"passed":true}')
    (diverged_repo / "untracked").touch()
    process = run(diverged_repo)
    assert process.returncode == 1
    assert "Uncommitted changes" in process.stderr
    assert not path.exists()


def test_merge_conflict_produces_no_result(diverged_repo):
    (diverged_repo / "uv.lock").write_text("conflict")
    git(diverged_repo, "commit", "-qam", "Conflicting update")
    process = run(diverged_repo)
    assert process.returncode == 1
    assert "Update the branch" in process.stderr
    assert not (diverged_repo / ".preflight/result.json").exists()


def test_failed_command_is_reported_and_later_checks_still_run(diverged_repo):
    path = diverged_repo / "ci/checks.toml"
    path.write_text(
        path.read_text().replace("cat uv.lock feature", "exit 7")
        + '\n[[checks]]\nname = "migration-lock"\nscope = "always"\ncommand = "true"\n'
    )
    git(diverged_repo, "commit", "-qam", "A failing check")
    process = run(diverged_repo)
    assert process.returncode == 1
    assert "Failed checks: lock" in process.stderr
    result = json.loads((diverged_repo / ".preflight/result.json").read_text())
    assert result["passed"] is False
    assert [(r["name"], r["exit_code"]) for r in result["checks"]] == [("lock", 7), ("migration-lock", 0)]


def test_profile_records_cleanup_outside_result_without_copying_secrets(diverged_repo, monkeypatch):
    monkeypatch.setenv("PREFLIGHT_PROFILE", "1")
    monkeypatch.setenv("API_TOKEN", "private-test-value")
    assert run(diverged_repo).returncode == 0
    folder = diverged_repo / ".preflight"
    trace = (folder / "spans.jsonl").read_text()
    assert "private-test-value" not in trace
    rows = [json.loads(line) for line in trace.splitlines()]
    assert [(row["phase"], row["name"]) for row in rows] == [
        ("checkout", ""),
        ("selection", ""),
        ("check", "lock"),
        ("teardown", "services"),
        ("publication", ""),
        ("teardown", "checkout"),
    ]
    times = [row[key] for row in rows for key in ("start", "end")]
    assert times == sorted(times)
    result = json.loads((folder / "result.json").read_text())
    assert result["version"] == 1
    assert set(result["checks"][0]) == {"name", "command", "exit_code", "duration_seconds", "log_sha256"}


def test_benchmark_excludes_provisioning_and_preserves_overlapping_wall_time(tmp_path):
    from scripts.benchmark_preflight import summarize

    spans = [
        {"phase": "setup", "check": "migrate", "name": "linux", "start": 1, "end": 5},
        {"phase": "check", "name": "migrate", "start": 1, "end": 8},
        {"phase": "check", "name": "unit", "start": 6, "end": 10},
    ]
    (tmp_path / "spans.jsonl").write_text("\n".join(map(json.dumps, spans)))
    record = {"seconds": 11}
    summarize(tmp_path, record)
    assert record["seconds"] == 11
    assert [row["execution"] for row in record["spans"] if row["phase"] == "check"] == [3, 4]


def test_profile_counts_worker_phases_once_and_excludes_case_values(tmp_path, monkeypatch):
    from scripts.benchmark_preflight import summarize

    (tmp_path / "profiles").mkdir()
    (tmp_path / "test_sample.py").write_text("""
import pytest

@pytest.fixture
def owned_data():
    return 1

@pytest.mark.parametrize("value", [1, 2], ids=["private-one", "private-two"])
def test_case(owned_data, value):
    assert value >= owned_data
""")
    monkeypatch.setenv("PREFLIGHT_PROFILES", str(tmp_path / "profiles"))
    monkeypatch.setenv("PYTHONPATH", str(RUNNER.parent))
    subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "2", "-p", "preflight_pytest", "-q"], cwd=tmp_path, check=True
    )
    files = list((tmp_path / "profiles").glob("*.json"))
    assert len(files) == 2
    run = {}
    summarize(tmp_path, run)
    profile = run["pytest"]
    assert set(profile["phases"]) == {"call", "setup", "teardown"}
    assert profile["modules"] == {"test_sample.py": pytest.approx(sum(profile["phases"].values()))}
    assert "owned_data" in profile["fixtures"]
    assert "private-" not in json.dumps(run)


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(RUNNER.parent))
    import preflight

    return preflight


def test_failed_prerequisite_blocks_drift_and_missing_partition_blocks_consumers(diverged_repo, runner, monkeypatch):
    executed = []

    def execute(self, check, stream):
        executed.append(check["name"])
        if check["name"] == "integration":
            return self.partitioned(
                "integration", "true", {"CI_REPORT_DIR": "reports", "CI_TEST_SHARD": "serial", "WORKERS": "1"}, 2
            )
        return int(check["name"] == "migrate")

    def linux(self, command, env=None, *, check=True):
        if env:
            folder = self.root / env["CI_REPORT_DIR"]
            folder.mkdir()
            index = int(env["CI_SERIAL_SHARD_INDEX"])
            (folder / "selection.json").write_text(
                json.dumps({"tier": "SERIAL", "index": index, "total": 2, "ids": [str(index)]})
            )
            (folder / "pytest-junit.xml").write_text("<testsuite><testcase/></testsuite>")
            if env["CI_SERIAL_SHARD_INDEX"] == "0":
                (folder / ".coverage").write_text("data")
            return 0
        # Execute the real file completeness guard. A merge here would mask a missing partition.
        assert "combine" not in command and "merge_ci_junit" not in command
        return subprocess.run(
            [
                "bash",
                "-ec",
                command.replace("scripts/preflight_partitions.py", str(RUNNER.with_name("preflight_partitions.py"))),
            ],
            cwd=self.root,
            check=check,
        ).returncode

    monkeypatch.setattr(runner.LocalRun, "execute", execute)
    monkeypatch.setattr(runner.LocalRun, "linux", linux)
    names = ["migrate", "schema-drift", "unit", "integration", "diff-coverage", "shards"]
    checks = [{"name": name, "runner": "linux", "command": "true"} for name in names]
    root = diverged_repo / "merge"
    identity = runner.checkout(diverged_repo, root)
    rows, _ = runner.schedule(checks, root, diverged_repo, identity, [], runner.Allocation(4, 24))
    assert executed == ["migrate", "unit", "integration"]
    assert [row["name"] for row in rows] == names
    assert [row["exit_code"] == 0 for row in rows] == [False, False, True, False, False, False]


def test_independent_groups_overlap_within_budget_and_keep_manifest_order(diverged_repo, runner, monkeypatch):
    from threading import Event

    started = Event()
    finished = Event()

    def execute(self, check, stream):
        stream.write(self.env["COMPOSE_PROJECT_NAME"].encode())
        if check["name"] == "lock":
            started.set()
            assert finished.wait(10)
        elif check["name"] == "health":
            assert started.wait(10)
            finished.set()
        else:
            assert finished.is_set(), "third group exceeded memory budget"
        return 0

    monkeypatch.setattr(runner.LocalRun, "execute", execute)
    monkeypatch.delenv("PREFLIGHT_SERIAL", raising=False)
    root = diverged_repo / "merge"
    identity = runner.checkout(diverged_repo, root)
    names = ["lock", "health", "pyright"]
    checks = [{"name": name, "command": f"echo {name}"} for name in names]
    rows, _ = runner.schedule(checks, root, diverged_repo, identity, [], runner.Allocation(3, 9))
    assert [(row["name"], row["command"], row["exit_code"]) for row in rows] == [
        (name, f"echo {name}", 0) for name in names
    ]
    logs = [(diverged_repo / f"{name}.log").read_bytes() for name in names]
    assert len(set(logs)) == 3
    assert [row["log_sha256"] for row in rows] == [sha256(data).hexdigest() for data in logs]


@pytest.mark.parametrize("cancel", [False, True], ids=["moving-base", "cancel"])
def test_interrupted_identity_never_leaves_a_success(diverged_repo, cancel):
    import time

    path = diverged_repo / "ci/checks.toml"
    output = diverged_repo / ".preflight"
    output.mkdir()
    result = output / "result.json"
    result.write_text('{"passed":true}')
    command = f"echo $$ > {output}/pid; while [ ! -f {output}/resume ]; do sleep 0.1; done"
    path.write_text(path.read_text().replace("cat uv.lock feature", command))
    git(diverged_repo, "commit", "-qam", "Wait at a running check")
    with subprocess.Popen(
        [sys.executable, str(RUNNER), "--full"], cwd=diverged_repo, stderr=subprocess.PIPE
    ) as process:
        try:
            deadline = time.monotonic() + 20
            while not (output / "pid").exists():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            if cancel:
                process.terminate()
            else:
                git(diverged_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                (output / "resume").touch()
            _, stderr = process.communicate(timeout=15)
            assert process.returncode != 0
            assert not result.exists()
            if cancel:
                import os

                with pytest.raises(ProcessLookupError):
                    os.kill(int((output / "pid").read_text()), 0)
            else:
                assert b"origin/main changed" in stderr
        finally:
            (output / "resume").touch()


def test_capacity_reserves_for_other_worktrees_and_caps_nested_workers(runner, monkeypatch, tmp_path):
    import preflight_capacity as resources

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(resources, "limits", lambda: runner.Allocation(10, 54))
    monkeypatch.setenv("PREFLIGHT_CPUS", "20")
    monkeypatch.setenv("PREFLIGHT_MEMORY_GIB", "16")
    with resources.capacity() as first, resources.capacity() as second:
        assert first == second == runner.Allocation(5, 16)
        assert first.workers == 1
        assert first.environment()["CARGO_BUILD_JOBS"] == "5"
    monkeypatch.setenv("PREFLIGHT_CPUS", "0")
    with pytest.raises(ValueError, match="PREFLIGHT_CPUS"), resources.capacity():
        pytest.fail("Invalid override accepted")


def test_cold_import_command_cannot_expand_to_host_cpu_count(diverged_repo, runner, monkeypatch):
    from threading import Event

    with runner.LocalRun(diverged_repo, "head", [], runner.Allocation(3, 4), Event()) as local:
        monkeypatch.setattr(local, "sync", lambda *_args: None)
        with (diverged_repo / "args").open("wb") as stream:
            assert local.execute({"name": "cold-imports", "command": "echo probe"}, stream) == 0
        assert (diverged_repo / "args").read_text().strip() == "probe --jobs 2"


def test_local_quickstart_never_takes_a_developers_container_names_or_ports(diverged_repo, runner, monkeypatch):
    from threading import Event

    import yaml

    class Loader(yaml.SafeLoader):
        """Keeps Compose's merge tags: they decide whether an override replaces the base value or adds to it."""

    Loader.add_multi_constructor(
        "!",
        lambda loader, tag, node: (
            tag,
            loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else node.value,
        ),
    )
    environments = []
    with runner.LocalRun(diverged_repo, "head", [], runner.Allocation(3, 4), Event()) as local:
        monkeypatch.setattr(local, "call", lambda _args, *, env, **_kwargs: environments.append(env) or 0)
        with (diverged_repo / "log").open("wb") as stream:
            assert local.execute({"name": "first-chat", "command": "true"}, stream) == 0
    # The same environment starts the stack and tears it down.
    start, teardown = environments
    assert start == teardown
    assert start["QUICKSTART_CONTAINER"].startswith(start["COMPOSE_PROJECT_NAME"])
    base, *overrides = (
        yaml.load((RUNNER.parents[1] / name).read_text(), Loader)["services"]  # noqa: S506 - a SafeLoader subclass
        for name in start["COMPOSE_FILE"].split(":")
    )
    # The services `make db-migrate-docker` and `make dev-db` start.
    for service in ("agentflow-dev", "db-migrate", "postgres", "redis"):
        name, ports = base[service].get("container_name"), base[service].get("ports", [])
        for override in (file.get(service, {}) for file in overrides):
            name = override.get("container_name", name)
            changed = override.get("ports", [])
            ports = changed[1] if isinstance(changed, tuple) else [*ports, *changed]
        assert name in (None, ("reset", "null"), "${QUICKSTART_CONTAINER}"), service
        # "127.0.0.1::8000" lets Docker choose the host port.
        assert [port for port in ports if not port.startswith("127.0.0.1::")] == [], service


def test_tiers_respect_memory_cpu_and_serial_override(runner, monkeypatch):
    import tomllib

    manifest = tomllib.loads((RUNNER.parents[1] / "ci/checks.toml").read_text())
    checks = {entry["name"]: entry for entry in manifest["checks"]}
    for tier in ("UNIT", "INTEGRATION", "CHANGED"):
        monkeypatch.setenv(f"PREFLIGHT_{tier}_WORKERS", "12")
        monkeypatch.delenv(f"PREFLIGHT_{tier}_PARTITIONS", raising=False)
    plan = runner.Allocation(8, 24).pytest_plan
    assert plan(checks["integration"]) == (4, 1)
    assert runner.Allocation(8, 16).pytest_plan(checks["integration"]) == (1, 4)
    assert runner.Allocation(2, 24).pytest_plan(manifest["changed"]) == (2, 1)
    monkeypatch.setenv("PREFLIGHT_INTEGRATION_WORKERS", "1")
    monkeypatch.setenv("PREFLIGHT_INTEGRATION_PARTITIONS", "2")
    assert plan(checks["integration"]) == (1, 2)
    assert plan(checks["unit"]) == (4, 1)


def test_local_never_exceeds_four_pytest_workers(runner, monkeypatch, tmp_path):
    from threading import Lock

    lock, active, peaks, order = Lock(), {}, [], []

    def run_group(key, checks, allocation, *_):
        workers = {"linux": allocation.workers, "host": 0}.get(key, 1)
        with lock:
            order.append(key)
            active[key] = workers
            peaks.append(sum(active.values()))
        time.sleep(0.05)
        with lock:
            del active[key]
        row = {"exit_code": 0, "start": 0, "end": 1}
        return key, {check["name"]: row for check in checks}, {"postgres": None, "redis": None}

    monkeypatch.delenv("PREFLIGHT_SERIAL", raising=False)
    monkeypatch.setattr(runner, "run_group", run_group)
    monkeypatch.setattr(runner.preflight_suites, "combine", lambda check, *_: {"name": check["name"]})
    suites = {"name": "other-suites", "runner": "linux", "ci_job": "suites", "suites": ["a", "b", "c", "d"]}
    checks = [
        {"name": "lock", "ci_job": "lint"},
        {"name": "collect", "ci_job": "collect"},
        {"name": "release-history", "ci_job": "security"},
        suites,
        {"name": "unit", "runner": "linux", "ci_job": "unit"},
    ]
    rows, _ = runner.schedule(checks, tmp_path, tmp_path, {}, [], runner.Allocation(11, 54), local=True)

    assert len(rows) == len(checks)
    assert order[0] == "linux"
    assert {"registered-0", "registered-1", "registered-tenant", "host-tests"} <= set(order)
    assert max(peaks) == 4


def test_replayed_partition_cannot_supply_missing_results(tmp_path):
    from scripts.preflight_partitions import verify

    report = tmp_path / "selection.json"
    (tmp_path / "pytest-junit.xml").write_text("<testsuite><testcase/></testsuite>")
    (tmp_path / ".coverage").write_bytes(b"data")
    report.write_text(json.dumps({"tier": "UNIT", "index": 0, "total": 2, "ids": ["a"]}))
    with pytest.raises(ValueError, match="duplicate partition"):
        verify("UNIT", [tmp_path, tmp_path])
    report.write_text(json.dumps({"tier": "UNIT", "index": 0, "total": 1, "ids": ["a", "a"]}))
    with pytest.raises(ValueError, match="Duplicate test"):
        verify("UNIT", [tmp_path])


def test_serial_shards_must_share_a_plan_and_run_every_split_test(tmp_path):
    from scripts.preflight_partitions import verify

    def shard(index, ids, modules):
        folder = tmp_path / str(index)
        folder.mkdir(exist_ok=True)
        plan = {"modules": modules, "split_ids": ["split.py::a", "split.py::b"]}
        record = {"tier": "SERIAL", "index": index, "total": 2, "ids": ids, "plan": plan}
        (folder / "selection.json").write_text(json.dumps(record))
        (folder / "pytest-junit.xml").write_text("<testsuite>" + "<testcase/>" * len(ids) + "</testsuite>")
        return folder

    modules = {"one.py": 0, "split.py": None}
    first = shard(0, ["one.py::t", "split.py::a"], modules)
    verify("SERIAL", [first, shard(1, ["split.py::b"], modules)], coverage=False)
    with pytest.raises(ValueError, match="Missing or duplicate partition"):
        verify("SERIAL", [first], coverage=False)
    with pytest.raises(ValueError, match="No SERIAL partitions"):
        verify("SERIAL", [], coverage=False)
    with pytest.raises(ValueError, match="1 tests ran in no partition, such as split.py::b"):
        verify("SERIAL", [first, shard(1, ["two.py::t"], modules)], coverage=False)
    # Each shard believes the other one runs one.py, so neither does.
    with pytest.raises(ValueError, match="Different shard plan"):
        verify("SERIAL", [first, shard(1, ["split.py::b"], {**modules, "one.py": 1})], coverage=False)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_the_hosted_merge_step_accepts_complete_shards(tmp_path, event):
    """Runs the step's own script: pushes to main collect no coverage, so they call the verifier differently."""
    commands = [
        step["command"]
        for step in tomllib.loads((REPO_ROOT / "ci/checks.toml").read_text())["setup"]
        if step.get("name") == "merge"
    ]
    assert len(commands) == 1
    (tmp_path / "scripts").symlink_to(REPO_ROOT / "scripts")
    reports = tmp_path / "test-reports/shards"
    plan = {"modules": {"split.py": None}, "split_ids": ["split.py::a", "split.py::b"]}
    for name, index, nodeid in (
        ("unit", 0, "unit.py::t"),
        ("integration-1", 0, "split.py::a"),
        ("integration-2", 1, "split.py::b"),
    ):
        folder = reports / f"ci-test-reports-{name}"
        folder.mkdir(parents=True)
        record = {"tier": "SERIAL", "index": index, "total": 2, "ids": [nodeid], "plan": plan}
        (folder / "selection.json").write_text(json.dumps(record))
        (folder / "pytest-junit.xml").write_text(
            '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0" time="1">'
            f'<testcase classname="m" name="{nodeid}" time="1"/></testsuite></testsuites>'
        )
        if event == "pull_request":
            (folder / ".coverage").write_text("data")

    def merge():
        return subprocess.run(
            ["bash", "-c", commands[0]],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "GITHUB_EVENT_NAME": event},
            capture_output=True,
            text=True,
        )

    complete = merge()
    assert complete.returncode == 0, complete.stdout + complete.stderr
    assert len(ET.parse(tmp_path / "test-reports/pytest-junit.xml").findall(".//testcase")) == 3
    (reports / "ci-test-reports-integration-2" / "selection.json").unlink()
    assert merge().returncode != 0


@pytest.mark.parametrize(("serial", "cpus", "projects"), [(False, 4, 2), (True, 4, 1), (False, 3, 1)])
def test_registered_lanes_preserve_selection_and_fail_closed(
    diverged_repo, runner, monkeypatch, serial, cpus, projects
):
    from threading import Barrier

    monkeypatch.setenv("PREFLIGHT_SERIAL", str(int(serial)))
    rendezvous = Barrier(projects, timeout=10)
    seen = []
    cleaned = []
    removed = []

    def build(self, target, *, owner):
        owner.callback(lambda: removed.append((target, len(cleaned))))
        return self.project + ":checks"

    monkeypatch.setattr(runner.LocalRun, "build", build)

    def execute(self, check, stream):
        if check["stack"]:
            self.callback(cleaned.append, self.project)
            rendezvous.wait()
            self.checks_image.get(self)
        stream.write(self.project.encode())
        for suite in check["suites"]:
            seen.append((suite, self.project, self.root))
            folder = self.reports / suite
            folder.mkdir(parents=True)
            (folder / "run.log").write_text(suite)
            (folder / "status").write_text("0 10 12")
            (folder / "phases.json").write_text('{"setup":0.1,"call":1,"teardown":0.2}')
            if suite != "missing":
                failure = "<failure/>" if suite == "failed" else ""
                (folder / "pytest-junit.xml").write_text(f"<testsuite><testcase>{failure}</testcase></testsuite>")
        return 0

    monkeypatch.setattr(runner.LocalRun, "execute", execute)
    root = diverged_repo / "merge"
    identity = runner.checkout(diverged_repo, root)
    checks = [
        {"name": name, "runner": "linux", "command": "true", "stack": stack, "suites": ids}
        for name, stack, ids in (
            ("stack-suites", True, ["stack-a", "stack-b", "stack-c"]),
            ("other-suites", False, ["missing", "ok", "failed"]),
        )
    ]
    rows, _ = runner.schedule(checks, root, diverged_repo, identity, [], runner.Allocation(cpus, 20))
    assert sorted(s for s, _, _ in seen) == sorted(s for check in checks for s in check["suites"])
    assert len({root for _, _, root in seen}) == len(set(cleaned)) == len(cleaned) == projects
    assert set(cleaned) == {project for _, project, _ in seen}
    assert removed == [("checks", projects)]
    assert [row["suites"] for row in rows] == [check["suites"] for check in checks]
    assert [row["exit_code"] for row in rows] == [0, 1]
    assert {s: r["exit_code"] for s, r in rows[1]["suite_results"].items()} == {"missing": 1, "ok": 0, "failed": 1}
    assert rows[1]["suite_results"]["ok"]["duration_seconds"] == 2


def test_registered_startup_failure_releases_every_project(diverged_repo, runner, monkeypatch):
    started = []
    closed = []

    def provision(self):
        started.append(self.project)
        self.callback(closed.append, self.project)
        raise subprocess.CalledProcessError(1, "start")

    monkeypatch.setattr(runner.LocalRun, "provision", provision)
    monkeypatch.delenv("PREFLIGHT_SERIAL", raising=False)
    root = diverged_repo / "merge"
    identity = runner.checkout(diverged_repo, root)
    check = {"name": "stack-suites", "runner": "linux", "command": "true", "suites": ["stack-a", "stack-b"]}
    rows, _ = runner.schedule([check], root, diverged_repo, identity, [], runner.Allocation(4, 20))
    assert len(set(started)) == 2
    assert sorted(closed) == sorted(started)
    assert rows[0]["exit_code"] == 1
    assert [r["exit_code"] for r in rows[0]["suite_results"].values()] == [1, 1]


@pytest.mark.parametrize("full", [True, False])
def test_registered_partition_matches_registry_without_paid_suite(runner, full):
    import tomllib

    root = RUNNER.parents[1]
    manifest = tomllib.loads((root / runner.MANIFEST).read_text())
    registry = json.loads((root / ".bugspray/suites.json").read_text())["suites"]
    path = "tests/stack_e2e/test_chat.py"
    expected = [s["id"] for s in registry if s["id"] != "live-e2e" and (full or path in s["changePaths"])]
    selected = list(
        runner.selected(
            root, {**manifest, "checks": [c for c in manifest["checks"] if c["scope"] == "registered"]}, [path], full
        )
    )
    lanes = runner.preflight_suites.partition(selected, runner.Allocation(5, 27), False)
    dispatched = (
        [s for lane in lanes.values() for check in lane for s in check["suites"]]
        if lanes
        else [s for check in selected for s in check.get("suites", [])]
    )
    if full:
        assert len(lanes) == 3
        for key, lane in lanes.items():
            if runner.preflight_suites.cost(key).cpus == 1:
                assert all(not check["stack"] for check in lane)
    assert expected
    assert sorted(dispatched) == sorted(expected)


def test_local_runs_every_pr_check_except_those_that_need_database_tests(diverged_repo):
    manifest = diverged_repo / "ci/checks.toml"
    manifest.write_text(
        manifest.read_text().replace('scope = "always"', 'scope = "elsewhere"')
        + """
[scope.elsewhere]
include = ["untouched/**"]

[changed]
name = "changed"
scope = "always"
mode = "changed"
command = "exit 1"
"""
        + "".join(
            f'''
[[checks]]
name = "{name}"
scope = "always"
mode = "full"
command = "{command}"
'''
            for name, command in (
                ("integration", "exit 1"),
                ("diff-coverage", "exit 1"),
                ("shards", "exit 1"),
                ("migration-lock", "true"),
            )
        )
    )
    git(diverged_repo, "commit", "-qam", "Configure the test jobs")
    process = subprocess.run(
        [sys.executable, str(RUNNER), "--local"], cwd=diverged_repo, capture_output=True, text=True
    )
    assert process.returncode == 0, process.stderr
    assert "Left to hosted CI: integration, diff-coverage, shards\n" in process.stdout
    result = json.loads((diverged_repo / ".preflight/result.json").read_text())
    assert [row["name"] for row in result["checks"]] == ["lock", "migration-lock"]
    # Only a complete run may claim to be one, and unit coverage alone is not the pull request's coverage.
    assert (result["full"], result["passed"], result["coverage"]) == (False, True, None)


@pytest.mark.parametrize("code", [0, 7])
def test_fast_reports_all_and_only_eligible_job_steps(diverged_repo, code):
    policy = diverged_repo / ".bugspray/preflight.json"
    policy.parent.mkdir()
    policy.write_text('{"eligibleChecks":["cold imports"],"manifestPath":"ci/checks.toml"}')
    manifest = diverged_repo / "ci/checks.toml"
    manifest.write_text(
        manifest.read_text().replace('name = "lock"', 'name = "excluded"')
        + f"""
workflow = "other.yml"
ci_job = "cold-imports"

[fast."ci.yml"]
cold-imports = "cold imports"

[[checks]]
name = "lock"
workflow = "ci.yml"
ci_job = "cold-imports"
command = "printf first; exit {code}"

[[checks]]
name = "migration-lock"
workflow = "ci.yml"
ci_job = "cold-imports"
command = "printf second"
"""
    )
    git(diverged_repo, "add", ".")
    git(diverged_repo, "commit", "-qm", "Configure fast checks")
    process = subprocess.run([sys.executable, str(RUNNER), "--fast"], cwd=diverged_repo)
    assert process.returncode == int(bool(code))
    output = diverged_repo / ".preflight"
    result = json.loads((output / "result.json").read_text())
    assert result["passed"] is (code == 0)
    assert not (output / "excluded.log").exists()
    (job,) = result["checks"]
    assert job["name"] == "cold imports"
    assert job["exit_code"] == code
    assert job["command"] == f"printf first; exit {code}\nprintf second"
    assert job["log_sha256"] == sha256(b"firstsecond").hexdigest()
