"""Select and run tests inside a prepared Linux environment. ``host.py`` (``make test-changed``) and preflight call it.

Service-free tests (``tests/unit``, ``tests/component``) and database tests need different environments, so each tier
is its own pytest session, as in CI. Both run at the same time and share the workers by how long each should take.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Collection
import contextlib
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import pickle
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SERVICE_FREE_ROOTS = ("tests/unit", "tests/component")
# The file that tells the workers of ``budget.py`` to start no more tests.
TIME_IS_UP = "time-is-up"
NOT_TESTS = {"__pycache__", "fixtures", "utils"}
MARKERS = "not real_api and not live and not performance and not release_history"
REDIS_PORT_BASE = 6400
# A worker takes about this long to start, so a shorter share of the tests is not worth one.
SECONDS_PER_WORKER = 5
# Without a result for this long, the failures so far are listed.
QUIET_SECONDS = 5
MOST_HUNG = 3
DATABASE_SERVER = "postgresql+asyncpg://agentflow:agentflow@localhost:5432/postgres"
# Each xdist worker moves these to its own server (scripts/ci_worker_isolation.py); one process uses the first.
DATABASE_ENV = {
    "REDIS_URL": f"redis://localhost:{REDIS_PORT_BASE}/0",
    "BUDGET_TEST_REDIS_URL": f"redis://localhost:{REDIS_PORT_BASE}/1",
    "PROVIDER_ACCOUNTING_TEST_REDIS_URL": f"redis://localhost:{REDIS_PORT_BASE}/0",
    "CI_REDIS_WORKER_PORT_BASE": str(REDIS_PORT_BASE),
}


def in_child(function: Callable[..., Any], *args: Any) -> Any:
    """Call ``function`` in a fork, so the modules it imports never reach the test sessions forked from here."""
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            os.close(reader)
            with os.fdopen(writer, "wb") as stream:
                stream.write(pickle.dumps(function(*args)))
            status = 0
        except BaseException:  # noqa: BLE001 - reported here, raised as one error by the parent
            traceback.print_exc()
        finally:
            sys.stderr.flush()
            os._exit(status)
    os.close(writer)
    with os.fdopen(reader, "rb") as stream:
        body = stream.read()
    _, status = os.waitpid(pid, 0)
    if status:
        raise SystemExit(f"{function.__name__} failed")
    return pickle.loads(body)  # noqa: S301 - this process's own child wrote it


def changed_against(base: str) -> list[str]:
    from scripts.changed_tests import changed_files

    return changed_files(base)


def read_change(path: Path) -> dict[str, tuple[str | None, str | None]]:
    """The text of each changed file before, from ``host.py``, and now. This tree has no history of its own."""
    return {name: (before, _text(ROOT / name)) for name, before in json.loads(path.read_text()).items()}


def _text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None


def choose_from_map(test_map: Path, change: Path) -> Any:
    """A ``selection.Choice``, or why the map is no use."""
    from scripts.local_tests.selection import Unusable, choose

    try:
        return choose(test_map, read_change(change), time.time())
    except Unusable as error:
        return str(error)


def plan_budget(
    tiers: list[list[str]], choice: Any, edited: list[str], limit: float, directory: Path
) -> tuple[float, list[float]]:
    """The expected seconds of work in all tests, and in each tier's tests that start before ``limit``.

    Writes the plan for the workers when the work exceeds ``limit``. ``choice``: a ``selection.Choice``, or None.
    """
    from scripts.local_tests import budget
    from scripts.local_tests.progress import recorded_seconds

    ci, local = recorded_seconds()
    known = ci | local
    paths = {path for tier in tiers for path in tier}
    tests = choice.tests if choice else [test for test in known if budget.module_of(test) in paths]
    seconds = {test: known.get(test, budget.UNRECORDED_SECONDS) for test in tests if budget.module_of(test) in paths}
    # A module with no known test counts as one worker's share.
    seconds |= dict.fromkeys(paths - {budget.module_of(test) for test in seconds}, float(SECONDS_PER_WORKER))
    plan = budget.Plan(
        edited=[path for path in edited if path in paths],
        early=budget.cheapest_per_reason(choice.reasons if choice else [], known),
    )
    started = set(seconds)
    if sum(seconds.values()) > limit:
        plan.save(directory)
        started = budget.seconds_until(limit, plan, seconds)
    by_tier = [sum(seconds[test] for test in started if budget.module_of(test) in tier) for tier in map(set, tiers)]
    return sum(seconds.values()), by_tier


def affected_modules(changed: list[str], cache: Path) -> list[str]:
    from scripts.changed_tests import related_tests

    return related_tests(changed, cache=cache)


def all_paths() -> list[str]:
    return sorted(
        f"tests/{entry.name}" for entry in (ROOT / "tests").iterdir() if entry.is_dir() and entry.name not in NOT_TESTS
    )


def is_service_free(path: str) -> bool:
    return path.startswith(SERVICE_FREE_ROOTS)


def existing_databases(connection: Any) -> set[str]:
    rows = connection.execute("SELECT datname FROM pg_database WHERE NOT datistemplate").fetchall()
    return {name for (name,) in rows} - {"postgres", "agentflow"}


def choose_databases(state: Path) -> tuple[str, str]:
    """Names of the two shared databases. Also drops what earlier runs left on this checkout's own server."""
    import psycopg

    from scripts.local_tests import kept_databases

    with psycopg.connect(DATABASE_SERVER.replace("+asyncpg", ""), autocommit=True) as connection:
        existing = existing_databases(connection)
        names = kept_databases.choose(state, existing)
        for name in existing - kept_databases.described(state):
            connection.execute(psycopg.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(psycopg.sql.Identifier(name)))
    return names


def remember_databases(state: Path, names: tuple[str, str], records: Path) -> None:
    import psycopg

    from scripts.local_tests import kept_databases

    with psycopg.connect(DATABASE_SERVER.replace("+asyncpg", "")) as connection:
        kept_databases.remember(state, names, records, existing_databases(connection))


def expected_seconds(paths: list[str], deselect: set[str]) -> float:
    """What the tests in ``paths`` took before. A path with no record counts as one worker's share."""
    from scripts.local_tests.progress import recorded_seconds

    ci, local = recorded_seconds()
    recorded = {nodeid: seconds for nodeid, seconds in (ci | local).items() if nodeid not in deselect}
    modules: Counter[str] = Counter()
    for nodeid, seconds in recorded.items():
        modules[nodeid.partition("::")[0]] += seconds
    total = 0.0
    for path in paths:
        if "::" in path:
            matching = [seconds for nodeid, seconds in recorded.items() if nodeid.startswith(path)]
        elif path.endswith(".py"):
            matching = [modules[path]] if path in modules else []
        else:
            matching = [seconds for name, seconds in modules.items() if name.startswith(path.rstrip("/") + "/")]
        total += sum(matching) if matching else SECONDS_PER_WORKER
    return total


def split_workers(total: int, seconds: list[float]) -> list[int]:
    """Share ``total`` workers between the tiers by expected time: at least one each, and none that has no work."""
    share = [total]
    if len(seconds) == 2:
        first = min(max(round(total * seconds[0] / (sum(seconds) or 1)), 1), max(total - 1, 1))
        share = [first, max(total - first, 1)]
    return [
        min(count, math.ceil(expected / SECONDS_PER_WORKER) or 1)
        for count, expected in zip(share, seconds, strict=True)
    ]


def start_redis(workers: int) -> None:
    for worker in range(workers):
        port = str(REDIS_PORT_BASE + worker)
        ready = ["redis-cli", "-p", port, "flushall"]
        if subprocess.run(ready, capture_output=True, check=False).returncode == 0:
            continue
        options = ["--databases", "64", "--daemonize", "yes", "--save", "", "--appendonly", "no"]
        subprocess.run(["redis-server", "--port", port, *options], check=True, stdout=subprocess.DEVNULL)
        for _ in range(100):
            if subprocess.run(ready, capture_output=True, check=False).returncode == 0:
                break
            time.sleep(0.05)
        else:
            raise SystemExit(f"redis-server did not start on port {port}")


@dataclass
class Session:
    name: str
    paths: list[str]
    workers: int
    directory: Path
    pid: int = 0
    exit_code: int | None = None
    collected: int | None = None
    # How many of those are in edited test files, which run however long it takes.
    edited: int = 0
    position: int = 0
    seconds: dict[str, float] = field(default_factory=dict)
    outcomes: dict[str, str] = field(default_factory=dict)

    @property
    def events(self) -> Path:
        return self.directory / f"{self.name}.events"

    @property
    def log(self) -> Path:
        return self.directory / f"{self.name}.log"

    def start(self, environment: dict[str, str], arguments: list[str]) -> None:
        self.events.touch()
        argv = [*self.paths, "-m", MARKERS, "--no-cov", "--timeout=300", "-p", "scripts.local_tests.progress"]
        argv += ["-p", "scripts.ci_worker_isolation", *arguments]
        if self.workers > 1:
            argv += ["--dist=worksteal"]
        self.pid = os.fork()
        if self.pid:
            return
        log = os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.dup2(log, 1)
        os.dup2(log, 2)
        os.environ.update(environment, AGENTFLOW_TEST_EVENTS=str(self.events))
        if "mutation_forkserver" in sys.modules:
            # Forked from server.py: the third-party packages are loaded, so fork the workers too.
            from mutation_forkserver import _exit, _run_command

            runner = ["scripts.local_tests.forked_workers", str(self.workers)] if self.workers > 1 else ["pytest"]
            _exit(_run_command(["-m", *runner, *argv]))
        if self.workers > 1:
            argv += ["-n", str(self.workers), "--max-worker-restart=0"]
        os.execv(sys.executable, [sys.executable, "-m", "pytest", *argv])

    def read(self) -> list[dict[str, Any]]:
        with self.events.open() as stream:
            stream.seek(self.position)
            text = stream.read()
        complete = text.rpartition("\n")[0]
        if not complete:
            return []
        self.position += len(complete.encode()) + 1
        return [json.loads(line) for line in complete.split("\n")]

    def poll(self) -> None:
        if self.exit_code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.exit_code = os.waitstatus_to_exitcode(status)


class Report:
    """Failures as they happen, one progress line, and the totals.

    While nothing finishes, the failures so far and what the run waits for. ``most_hung``: give up after so many tests
    that hit their time limit, because an edit that makes three hang often makes the rest hang too.
    """

    def __init__(
        self, sessions: list[Session], started: float, *, terminal: bool = False, most_hung: int | None = None
    ) -> None:
        self.sessions = sessions
        self.started = started
        self.first_test: float | None = None
        self.terminal = terminal
        self.printed = 0.0
        self.failures: list[str] = []
        self.interrupted = False
        self.most_hung = most_hung
        self.first_start: float | None = None
        self.time_is_up = False
        self.hung: set[str] = set()
        self.running: dict[str, float] = {}
        self.last_result = time.monotonic()
        self.summarized = 0

    @property
    def gives_up(self) -> bool:
        return self.most_hung is not None and len(self.hung) >= self.most_hung

    def say(self, text: str = "") -> None:
        print(("\r\033[K" if self.terminal else "") + text, flush=True)

    def take(self, session: Session, event: dict[str, Any]) -> None:
        if event["event"] == "collected":
            session.collected, session.edited = event["count"], event["edited"]
            return
        if event["event"] == "error":
            self.fail(event["id"], "could not be collected", event["detail"])
            return
        if event["event"] == "start":
            self.running[event["id"]] = time.monotonic()
            self.first_start = self.first_start or time.monotonic()
            return
        if self.first_test is None:
            self.first_test = time.monotonic() - self.started
        self.last_result = time.monotonic()
        name, outcome = event["id"], event["outcome"]
        if event["when"] == "teardown":
            self.running.pop(name, None)
        session.seconds[name] = session.seconds.get(name, 0.0) + event["seconds"]
        if outcome == "failed":
            hung = "from pytest-timeout" in event["detail"]
            if hung:  # in the call, while cleaning up, or both
                self.hung.add(event["id"])
            what = f"hung: stopped after {event['seconds']:.0f} s" if hung else "failed"
            self.fail(name, f"{what} in {event['when']}", event["detail"])
            session.outcomes[name] = "failed"
        elif event["when"] == "call" or outcome != "passed":
            session.outcomes.setdefault(name, outcome)

    def fail(self, name: str, what: str, detail: str) -> None:
        if name not in self.failures:
            self.failures.append(name)
        self.say(f"\nFAILED {name} ({what})\n{detail}\n")

    def progress(self) -> None:
        now = time.monotonic()
        if len(self.failures) > self.summarized and self.running and now - self.last_result > QUIET_SECONDS:
            self.summarized = len(self.failures)
            self.list_failures("Failed so far")
            self.say("Still running:")
            for name, since in self.running.items():
                self.say(f"  {name} ({now - since:.0f} s)")
        if now - self.printed < (0.2 if self.terminal else 15):
            return
        self.printed = now
        done = sum(len(session.outcomes) for session in self.sessions)
        counts = [session.collected for session in self.sessions]
        total = str(sum(count or 0 for count in counts)) if all(count is not None for count in counts) else "?"
        line = f"{done}/{total} tests, {len(self.failures)} failed, {now - self.started:.0f} s"
        if not done:
            line = f"Starting: {now - self.started:.0f} s"
        if self.terminal:
            print(f"\r\033[K{line}", end="", flush=True)
        else:
            print(line, flush=True)

    @property
    def not_run(self) -> int:
        """How many tests were left out because the time was up."""
        if not self.time_is_up or self.interrupted:
            return 0
        return sum((session.collected or 0) - len(session.outcomes) for session in self.sessions)

    def incomplete(self, edited: Collection[str]) -> tuple[str, bool]:
        """The last line of a run that left tests out, and whether every test in an edited test file ran."""
        ran = sum(len(session.outcomes) for session in self.sessions)
        result = f"{len(self.failures)} failed" if self.failures else "none failed"
        line = (
            f"INCOMPLETE: {ran:,} of {ran + self.not_run:,} affected tests ran, {result}. "
            f"{self.not_run:,} were not run; hosted CI runs them. Run them here with ALL_AFFECTED=1."
        )
        own = sum(name.partition("::")[0] in edited for session in self.sessions for name in session.outcomes)
        left = sum(session.edited for session in self.sessions) - own
        if left:
            line = f"INCOMPLETE: {left} tests in test files you edited did not run. {line.removeprefix('INCOMPLETE: ')}"
        return line, not left

    def list_failures(self, title: str) -> None:
        self.say(f"\n{title}:")
        for name in self.failures:
            self.say(f"  {name}")

    def finish(self, *, asked: bool) -> int:
        """Print the totals and return the exit code. ``asked``: the caller named tests or passed pytest arguments."""
        outcomes = [outcome for session in self.sessions for outcome in session.outcomes.values()]
        code = 0
        for session in self.sessions:
            # 5: no test matched the markers or the -k expression.
            if session.exit_code not in (0, 5):
                code = 1
                # 1: tests failed, and every other one ran. Anything else, or a gap, means the session broke off.
                missing = (session.collected or 0) - len(session.outcomes)
                broke_off = session.exit_code != 1 or (missing and not self.time_is_up) or not self.failures
                if broke_off and not self.interrupted:
                    self.say(f"\nThe {session.name} session stopped early with exit code {session.exit_code}.")
                    self.say(f"{missing} of its {session.collected or 0} tests did not run. The end of its log:")
                    self.say("\n".join(session.log.read_text(errors="replace").splitlines()[-40:]))
        slowest = sorted(
            ((seconds, name) for session in self.sessions for name, seconds in session.seconds.items()), reverse=True
        )
        if len(outcomes) > 20:
            self.say("\nSlowest tests:")
            for seconds, name in slowest[:5]:
                self.say(f"  {seconds:6.1f} s  {name}")
        if self.failures:
            self.list_failures("Failed")
        if asked and not outcomes and code == 0:
            self.say("\nNo test matches what you asked for. Check the test names and the -k expression.")
            return 5
        parts = [f"{outcomes.count(kind)} {kind}" for kind in ("passed", "failed", "skipped", "xfailed")]
        summary = ", ".join(part for part in parts if not part.startswith("0 ")) or "No tests ran"
        first = f" (first test after {self.first_test:.1f} s)" if self.first_test is not None else ""
        if self.gives_up and self.interrupted:
            left = sum(session.collected or 0 for session in self.sessions) - len(outcomes)
            self.say(f"\nStopped early because {len(self.hung)} tests hung. {left} tests did not run.")
        elif self.interrupted:
            summary = f"Interrupted: {summary}"
        elif self.not_run:
            summary = f"Of the tests that ran: {summary}"
        self.say(f"\n{summary} in {time.monotonic() - self.started:.1f} s{first}")
        return code


def explain(changed: list[str], paths: list[str]) -> None:
    own = [path for path in paths if path in set(changed)]
    print(f"{len(changed)} changed files select {len(paths)} test modules:")
    print(f"  {len(own)} changed themselves, {len(paths) - len(own)} import changed code")
    for path in paths[:10]:
        print(f"  {path}")
    if len(paths) > 10:
        print(f"  ... and {len(paths) - 10} more")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--all", action="store_true", help="run every test")
    what.add_argument("--base", help="run what the changes against this ref affect")
    what.add_argument("--change", type=Path, help="run what these files affect: JSON, path to its text before")
    parser.add_argument("--map", type=Path, help="with --change: the test map to select with")
    parser.add_argument("--map-unchecked", action="store_true", help="exit when the map is no use: a newer may exist")
    parser.add_argument("--no-map", help="with --change: why there is no map")
    parser.add_argument("--tier", choices=("all", "unit"), default="all")
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--state", type=Path, help="directory kept between runs; also keeps the databases")
    parser.add_argument("--terminal", action="store_true", help="a person watches: keep one progress line")
    parser.add_argument("--budget", type=float, default=0, help="with --change: minutes of tests to run; 0: all")
    parser.add_argument("--started", type=float, default=0.0, help="seconds already spent before this process")
    parser.add_argument("pytest", nargs="*", help="after --: tests to run instead, and other pytest arguments")
    options = parser.parse_args()
    started = time.monotonic() - options.started
    directory = Path(tempfile.mkdtemp(prefix="local-tests-"))
    state = options.state or directory
    state.mkdir(parents=True, exist_ok=True)
    os.environ["AGENTFLOW_TEST_DURATIONS"] = str(state / "passed-seconds.json")

    choice: Any = None
    named = [argument for argument in options.pytest if (ROOT / argument.split("::")[0]).exists()]
    options.pytest = [argument for argument in options.pytest if argument not in named]
    deselect: set[str] = set()

    def in_tier(paths: list[str]) -> list[str]:
        return [path for path in paths if options.tier == "all" or is_service_free(path)]

    if options.all:
        paths = in_tier(all_paths())
        print(f"Running every {'unit and component ' if options.tier == 'unit' else ''}test.")
    elif named:
        paths = in_tier(named)
        print(f"Running the tests you named: {', '.join(paths)}")
    else:
        chosen = options.no_map
        if options.map:
            chosen = in_child(choose_from_map, options.map, options.change)
        if chosen and not isinstance(chosen, str):
            choice = chosen
            deselect = choice.deselect
            paths = in_tier(choice.modules)
            print("\n".join(choice.explanation))
        else:
            if chosen and options.map_unchecked:
                from scripts.local_tests.host import MAP_REFUSED

                print(f"The test map on this machine is no use: {chosen}. Looking for a newer one.")
                shutil.rmtree(directory)
                return MAP_REFUSED
            if chosen:
                print(f"Not using the test map: {chosen}. Picking whole test modules by what they import instead.")
            changed = in_child(changed_against, options.base) if options.base else list(read_change(options.change))
            paths = in_tier(in_child(affected_modules, changed, state / "imports.pickle") if changed else [])
            explain(changed, paths)
        print("This is a shortcut for local work. Hosted CI runs every test.")
    tiers = [
        (name, selected)
        for name, selected in (
            ("database", [path for path in paths if not is_service_free(path)]),
            ("unit", [path for path in paths if is_service_free(path)]),
        )
        if selected
    ]
    if not tiers:
        print("Nothing to run: no test is known to use the changed files. Add ALL=1 to run every test.")
        shutil.rmtree(directory)
        return 0
    edited: list[str] = []
    budget = options.budget * 60 if options.change and not named else 0
    if budget:
        edited = list(read_change(options.change))
        limit = budget * options.workers
        expected, seconds = in_child(plan_budget, [paths for _, paths in tiers], choice, edited, limit, directory)
        if expected <= limit:
            budget = 0
        else:
            print(
                f"These tests would take about {math.ceil(expected / options.workers / 60)} minutes here. Running the "
                f"ones closest to your change for {options.budget:g} minutes; ALL_AFFECTED=1 runs them all."
            )
    else:
        seconds = in_child(lambda: [expected_seconds(selected, deselect) for _, selected in tiers])
    workers = split_workers(options.workers, seconds)
    sessions = [
        Session(name, selected, count, directory) for (name, selected), count in zip(tiers, workers, strict=True)
    ]
    print(", ".join(f"{session.workers} workers for {session.name} tests" for session in sessions), flush=True)
    python_path = os.pathsep.join(filter(None, (str(ROOT), os.environ.get("PYTHONPATH"))))
    common = {"OPENAI_API_KEY": "dummy-openai-key-for-testing", "OMP_NUM_THREADS": "1", "PYTHONPATH": python_path}
    for name in ("DATABASE_URL", *DATABASE_ENV):
        os.environ.pop(name, None)
    if options.change:
        common["AGENTFLOW_TEST_SHORT_LIMITS"] = "1"
    if budget:
        common["AGENTFLOW_TEST_BUDGET"] = str(directory)
    if deselect:
        common["AGENTFLOW_TEST_DESELECT"] = str(directory / "deselect.json")
        (directory / "deselect.json").write_text(json.dumps(sorted(deselect)))
    kept: tuple[str, str] | None = None
    for session in sessions:
        environment = dict(common)
        if session.name == "database":
            start_redis(session.workers)
            environment.update(DATABASE_ENV, DATABASE_URL=DATABASE_SERVER)
            if options.state:
                kept = in_child(choose_databases, state)
                template, source = kept
                environment.update(
                    AGENTFLOW_TEST_KEEP_SHARED="1",
                    AGENTFLOW_TEST_BUILD_INPUTS=str(directory / "inputs"),
                    AGENTFLOW_TEST_SHARED_TEMPLATE=template,
                    AGENTFLOW_TEST_SHARED_SESSION=source,
                )
        session.start(environment, options.pytest)

    report = Report(sessions, started, terminal=options.terminal, most_hung=MOST_HUNG if options.change else None)
    with contextlib.suppress(KeyboardInterrupt):
        while any(session.exit_code is None for session in sessions):
            for session in sessions:
                session.poll()
                for event in session.read():
                    report.take(session, event)
            if (
                budget
                and not report.time_is_up
                and report.first_start
                and time.monotonic() - report.first_start > budget
            ):
                (directory / TIME_IS_UP).touch()
                report.time_is_up = True
            report.progress()
            if report.gives_up:
                # As if the user had interrupted the run. ``server.py`` gave it a process group of its own.
                os.killpg(os.getpgrp(), signal.SIGINT)
            time.sleep(0.05)
    for session in sessions:
        for event in session.read():
            report.take(session, event)
    if any(session.exit_code is None for session in sessions):
        # The sessions got the same interrupt. Let them drop their databases.
        report.interrupted = True
        for session in sessions:
            if session.exit_code is None:
                _, status = os.waitpid(session.pid, 0)
                session.exit_code = os.waitstatus_to_exitcode(status)
    if kept:
        in_child(remember_databases, state, kept, directory / "inputs")
    durations = Path(os.environ["AGENTFLOW_TEST_DURATIONS"])
    merged = json.loads(durations.read_text()) if durations.exists() else {}
    for session in sessions:
        # A failed test may have hung, which says nothing about how long it takes.
        passed = {name: value for name, value in session.seconds.items() if session.outcomes.get(name) == "passed"}
        merged.update({name: round(value, 2) for name, value in passed.items()})
    durations.write_text(json.dumps(merged))
    code = report.finish(asked=bool(named or options.pytest))
    incomplete = None
    if report.not_run:
        incomplete, edited_ran = report.incomplete(edited)
        code = code if edited_ran else 1
    if code == 0:
        shutil.rmtree(directory)
    elif not report.interrupted:
        print(f"Full pytest logs in the container: {directory}")
    if incomplete:
        print(incomplete, flush=True)
    return code


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.exit(main())
