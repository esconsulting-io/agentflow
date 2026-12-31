"""``make test-changed``: run the tests a change affects, or all of them, without setting anything up.

The tests run in a Linux container built for this machine's own architecture, next to PostgreSQL and Redis, so they
need only Docker. The containers belong to this checkout, stay warm between runs and stop after four idle hours.
Each run copies the files that changed since the last one, then starts ``run.py`` through the fork server
(``server.py``), which already holds the third-party imports.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import time
from typing import Any
import zipfile

ROOT = Path(__file__).resolve().parents[2]
CACHE = Path.home() / ".cache" / "agentflow" / "tests"
DOCKERFILES = ("Dockerfile", "ci/preflight.Dockerfile")
# Everything the image's `checks` stage copies in or is built from.
IMAGE_INPUTS = (
    *DOCKERFILES,
    "web/patches/@openpresentation__opf-pptx@0.40.0.patch",
    "presentation-engine/package.json",
    "presentation-engine/package-lock.json",
    "presentation-engine/run.mjs",
    "presentation-engine/tabler-icons.svg",
    "presentation-engine/TABLER-LICENSE.txt",
    ".python-version",
    "agentflow_core/knowledge/constants.py",
    "pyproject.toml",
    "agentflow_core/sandbox/pyodide/assets.json",
    "agentflow_core/sandbox/sugarbun.ref",
    "agentflow_core/scripts/fetch_pyodide_assets.py",
    "agentflow_core/scripts/prefetch_semantic_model.py",
    "uv.lock",
)
SERVER_FILES = ("scripts/local_tests/server.py", "scripts/mutation_forkserver.py", "scripts/cold_import_worker.py")
COMPOSE_FILES = ("docker/compose.local.yml", "ci/preflight.compose.yml", "ci/tests.compose.yml")
GIB = 1 << 30
STATE = "/var/local-tests"  # in the container, kept between runs
# What .github/workflows/test-map.yml publishes.
MAP_ARTIFACT = "test-map"
MAP_CHECK_SECONDS = 15 * 60
MAP_KEPT_SECONDS = 2 * 86400
# How long the affected tests may run before the rest is left to hosted CI.
BUDGET_MINUTES = 2
# run.py's exit code for a map it cannot use, when the host has not just asked for a newer one.
MAP_REFUSED = 76
# Interrupts the client of a run whose host process is gone. The pattern does not match the shell that runs it.
STOP_RUN = "pkill -INT -f 'server[.]py run'"
# One worker at its largest, and what PostgreSQL, the fork server and the sandbox need beside the workers.
WORKER_GIB = 1.5
SERVICES_GIB = 4
LOAD_SAMPLE_SECONDS = 0.5


def output(*command: str) -> str:
    return subprocess.check_output(command, cwd=ROOT, text=True).strip()


def digest(paths: tuple[str, ...]) -> str:
    value = hashlib.sha256()
    for path in paths:
        value.update(path.encode() + b"\0" + (ROOT / path).read_bytes() + b"\0")
    return value.hexdigest()[:12]


def docker_limits() -> tuple[int, float]:
    """CPUs and GiB of the Docker engine: on macOS those of its virtual machine."""
    try:
        cpus, memory = output("docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}").split()
    except (FileNotFoundError, subprocess.CalledProcessError, ValueError):
        raise SystemExit(
            "Docker is not running. The tests run in a container, so start Docker and try again."
        ) from None
    return int(cpus), int(memory) / GIB


def free_gib(total: float) -> float:
    """Memory a run can use. Linux shares it with everything else; a macOS Docker VM has its own."""
    if platform.system() != "Linux":
        return total
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return min(total, int(line.split()[1]) / (1 << 20))
    return total


def fast_cores(available: int) -> int:
    """Performance cores on Apple silicon: a worker on an efficiency core holds up the end of a run."""
    if platform.system() != "Darwin":
        return available
    with contextlib.suppress(subprocess.CalledProcessError, ValueError):
        return min(available, int(output("sysctl", "-n", "hw.perflevel0.physicalcpu")))
    return available


def cpu_ticks() -> tuple[int, int] | None:
    """Busy and total processor time of this machine since it started, summed over its cores."""
    if platform.system() == "Linux":
        # user nice system idle iowait irq softirq steal
        ticks = [int(value) for value in Path("/proc/stat").read_text().partition("\n")[0].split()[1:9]]
        return sum(ticks) - ticks[3] - ticks[4], sum(ticks)
    if platform.system() == "Darwin":
        library = ctypes.CDLL(None)
        library.mach_host_self.restype = ctypes.c_uint
        values = (ctypes.c_uint * 4)()  # user system idle nice
        count = ctypes.c_uint(len(values))
        host_cpu_load_info = 3
        host = ctypes.c_uint(library.mach_host_self())
        if library.host_statistics(host, host_cpu_load_info, values, ctypes.byref(count)) == 0:
            return sum(values) - values[2], sum(values)
    return None


def busy_cores() -> float:
    """How many cores' worth of work other programs are doing now. 0 when this system does not say."""
    before = cpu_ticks()
    time.sleep(LOAD_SAMPLE_SECONDS)
    after = cpu_ticks()
    if before is None or after is None or after[1] <= before[1]:
        return 0.0
    return (os.cpu_count() or 1) * (after[0] - before[0]) / (after[1] - before[1])


def worker_count(cpus: int, gib: float, cores: int, busy: float) -> tuple[int, str]:
    """Workers for this run and why. ``cores`` is all of this machine's; Docker may be given only ``cpus`` of them.

    Tests that start processes and wait for them fail when the workers and everything else together want more than
    the machine has. A quarter of the fast cores is kept even then, so a busy machine slows a run but never stops it.
    """
    if override := os.environ.get("TEST_WORKERS"):
        return max(1, int(override)), "TEST_WORKERS"
    fast = fast_cores(cpus)
    limits = {
        f"{fast} fast cores": fast,
        f"{busy:.0f} of {cores} cores are busy": max(math.ceil(fast / 4), int(cores - busy + 0.5)),
        f"{gib:.0f} GiB of memory is free": int((gib - SERVICES_GIB) / WORKER_GIB),
    }
    reason = min(limits, key=lambda name: limits[name])
    return max(1, limits[reason]), reason


class Project:
    def __init__(self, cpus: int, gib: float) -> None:
        name = hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]
        self.name = f"agentflow-tests-{name}"
        self.runner = f"{self.name}-runner-1"
        self.image = f"agentflow-tests:{digest(IMAGE_INPUTS)}"
        self.record = CACHE / f"{self.name}.json"
        self.compose = ["docker", "compose", "--project-directory", str(ROOT), "-p", self.name]
        for path in COMPOSE_FILES:
            self.compose += ["-f", path]
        self.environment = {
            **os.environ,
            "PREFLIGHT_IMAGE": self.image,
            "PREFLIGHT_CPUS": str(cpus),
            "PREFLIGHT_RUNNER_GIB": str(max(2, int(gib))),
            # Both files are only ceilings: pages are used as databases are written.
            "TESTS_POSTGRES_GIB": str(max(2, int(gib / 3))),
        }

    def build(self) -> None:
        if subprocess.run(["docker", "image", "inspect", self.image], capture_output=True, check=False).returncode == 0:
            return
        print("Building the test image. This happens once, and again when dependencies change.", flush=True)
        subprocess.run(["make", "--no-print-directory", "sugarbun-source"], cwd=ROOT, check=True)
        dockerfile = "\n".join((ROOT / path).read_text() for path in DOCKERFILES)
        build = ["docker", "build", "-f", "-", "--target", "checks", "-t", self.image]
        build += ["--build-context", "sugarbun-source=.sugarbun-source", "."]
        subprocess.run(build, cwd=ROOT, input=dockerfile, text=True, check=True)

    def container(self) -> str | None:
        """The running runner's id, when it uses the current image."""
        inspect = ["docker", "inspect", "--format", "{{.State.Running}} {{.Config.Image}} {{.Id}}", self.runner]
        found = subprocess.run(inspect, capture_output=True, text=True, check=False)
        running, image, identity = found.stdout.split() if found.returncode == 0 else ("false", "", "")
        return identity if running == "true" and image == self.image else None

    def start(self) -> str:
        if identity := self.container():
            return identity
        remove_stopped_projects()
        self.build()
        print("Starting PostgreSQL and the test runner.", flush=True)
        up = [*self.compose, "up", "-d", "--wait", "--force-recreate", "runner", "postgres"]
        done = subprocess.run(up, cwd=ROOT, env=self.environment, capture_output=True, text=True, check=False)
        identity = self.container()
        if done.returncode or identity is None:
            raise SystemExit(f"The test containers did not start:\n{done.stderr}")
        return identity

    def execute(self, *command: str, **options: object) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", "exec", "-i", self.runner, *command], check=True, **options)

    def copy_source(self, container: str) -> int:
        """Make the container's tree match this one, sending only what changed since the last run."""
        record = json.loads(self.record.read_text()) if self.record.exists() else {}
        before = record.get("files", {}) if record.get("container") == container else {}
        listed = output("git", "ls-files", "-z", "-co", "--exclude-standard").split("\0")
        files = {}
        for name in filter(None, listed):
            with contextlib.suppress(FileNotFoundError):
                status = (ROOT / name).lstat()
                # The last one also moves when a tool restores the modification time.
                files[name] = [status.st_mtime_ns, status.st_size, status.st_mode, status.st_ctime_ns]
        changed = [name for name, stamp in files.items() if before.get(name) != stamp]
        removed = [name for name in before if name not in files]
        if not changed and not removed:
            return 0
        # A failed copy must not look complete.
        self.record.unlink(missing_ok=True)
        if removed:
            self.execute("xargs", "-0", "rm", "-f", "--", input="\0".join(removed).encode())
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for name in changed:
                tar.add(ROOT / name, arcname=name, recursive=False)
        self.execute("tar", "--no-same-owner", "-xf", "-", "-C", "/app", input=archive.getvalue())
        # Some tests list the repository's files with git. The container has its own index and no history.
        commit = "git add -A && git -c user.name=tests -c user.email=tests@localhost commit -qm sync --allow-empty"
        self.execute("sh", "-c", f"git init -q . 2>/dev/null; {commit}", stdout=subprocess.DEVNULL)
        CACHE.mkdir(parents=True, exist_ok=True)
        self.record.write_text(json.dumps({"container": container, "files": files}))
        return len(changed) + len(removed)

    def serve(self) -> str:
        """Start the fork server unless this version of it is already running; return its socket."""
        path = f"/tmp/server-{digest(SERVER_FILES)}.sock"  # noqa: S108 - inside the container
        modules = f"/cache/modules-{self.image.partition(':')[2]}.json"
        command = (
            f"touch /tmp/used; {STOP_RUN}; running=$(cat /tmp/server.pid 2>/dev/null); "
            f'if [ -n "$running" ] && kill -0 $running 2>/dev/null; then test -S {path} && exit; kill $running; fi; '
            f"rm -f {path}; "  # left by a server of this version that a server of another one replaced
            f"PYTHONPATH=/app/scripts setsid python -P scripts/local_tests/server.py serve {path} /app {modules} "
            ">/tmp/server.log 2>&1 & "
            "echo $! >/tmp/server.pid; "
            f"while ! test -S {path}; do kill -0 $! 2>/dev/null || {{ cat /tmp/server.log; exit 1; }}; sleep 0.1; done"
        )
        subprocess.run(["docker", "exec", self.runner, "sh", "-c", command], check=True)
        return path

    def copy_choice_inputs(self, change: dict[str, str | None], *, check_now: bool = False) -> list[str]:
        """Give the container what it picks tests from. Returns the arguments for ``run.py``."""
        write = ["sh", "-c", f"mkdir -p {STATE} && cat > {STATE}/change.json"]
        self.execute(*write, input=json.dumps(change).encode())
        arguments = ["--change", f"{STATE}/change.json"]
        try:
            test_map, checked = fitting_map(check_now)
        except MapUnavailable as error:
            return [*arguments, "--no-map", str(error)]
        target = f"{STATE}/{test_map.name}"
        present = ["docker", "exec", self.runner, "test", "-e", target]
        if subprocess.run(present, check=False).returncode:
            self.execute("sh", "-c", f"rm -f {STATE}/test-map-*")
            subprocess.run(["docker", "cp", "-q", str(test_map), f"{self.runner}:{target}.part"], check=True)
            self.execute("mv", f"{target}.part", target)
        return [*arguments, "--map", target, *([] if checked else ["--map-unchecked"])]


class MapUnavailable(Exception):
    """Why there is no test map on this machine."""


def fitting_map(check_now: bool = False) -> tuple[Path, bool]:
    """The test map for this checkout, and whether GitHub was asked for maps now instead of some minutes ago."""
    listing = CACHE / "test-maps.json"
    asked = check_now or not listing.exists() or time.time() - listing.stat().st_mtime > MAP_CHECK_SECONDS
    try:
        if asked:
            found = gh("api", f"repos/{{owner}}/{{repo}}/actions/artifacts?name={MAP_ARTIFACT}&per_page=100")
            write(listing, json.dumps(from_main(json.loads(found)["artifacts"])).encode())
        maps = json.loads(listing.read_text())
        if not maps:
            raise MapUnavailable("main has not published one")
        path = CACHE / f"test-map-{choose_map(maps)}.sqlite"
        if not path.exists():
            print("Downloading a test map.", flush=True)
            found = gh("api", f"repos/{{owner}}/{{repo}}/actions/artifacts/{path.stem.rpartition('-')[2]}/zip")
            write(path, zipfile.ZipFile(io.BytesIO(found)).read("test-map.sqlite"))
    except MapUnavailable:
        path = max(CACHE.glob("test-map-*.sqlite"), key=lambda path: path.stat().st_mtime, default=None)
        if path is None:
            raise
        if listing.exists():
            listing.touch()
    path.touch()
    for old in CACHE.glob("test-map-*.sqlite"):
        if time.time() - old.stat().st_mtime > MAP_KEPT_SECONDS:
            old.unlink(missing_ok=True)
    return path, asked


def write(path: Path, content: bytes) -> None:
    """Other checkouts read the same files, so they never see half of one."""
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    part.write_bytes(content)
    part.rename(path)


def from_main(artifacts: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """The identity and commit of the ``artifacts`` that runs on this repository's own main made, newest first.

    The branch name is not enough: a pull request from a fork's main branch runs under the name ``main`` too.
    """
    return [
        (artifact["id"], artifact["workflow_run"]["head_sha"])
        for artifact in artifacts
        if artifact["workflow_run"]["head_repository_id"] == artifact["workflow_run"]["repository_id"]
        and artifact["workflow_run"]["head_branch"] == "main"
        and not artifact["expired"]
    ]


def choose_map(maps: list[tuple[int, str]]) -> int:
    """The newest map of a commit that this checkout contains.

    A map of later code misses far more: it does not know what tests entered before that code changed.
    """
    contained = set(output("git", "rev-list", "--max-count=5000", "HEAD").split())
    for identity, commit in maps:
        if commit in contained:
            return identity
    print("This branch is older than every test map, so some affected tests may be missed. Merge main to fix that.")
    return maps[-1][0]


def gh(*arguments: str) -> bytes:
    try:
        return subprocess.run(["gh", *arguments], cwd=ROOT, capture_output=True, check=True, timeout=60).stdout
    except FileNotFoundError:
        raise MapUnavailable("downloading it needs the GitHub CLI (gh)") from None
    except subprocess.TimeoutExpired:
        raise MapUnavailable("GitHub did not answer within a minute") from None
    except subprocess.CalledProcessError as error:
        reason = error.stderr.decode(errors="replace").strip().partition("\n")[0]
        raise MapUnavailable(f"gh could not download it ({reason})") from None


def remove_stopped_projects() -> None:
    """Remove the containers of checkouts whose runner has stopped after its idle time, with their databases."""
    stopped = output(
        *("docker", "ps", "-a", "--filter", "status=exited", "--filter", "name=^agentflow-tests-[0-9a-f]{8}-runner-1$"),
        *("--format", "{{.Names}}"),
    )
    for runner in stopped.split():
        project = runner.removesuffix("-runner-1")
        subprocess.run(["docker", "rm", "-f", f"{project}-postgres-1", runner], capture_output=True, check=False)
        subprocess.run(["docker", "network", "rm", f"{project}_default"], capture_output=True, check=False)


def changed_files(base: str) -> dict[str, str | None]:
    """Each file that differs from the merge base with ``base``, and its text there (``None``: it did not exist)."""
    merge_base = output("git", "merge-base", base, "HEAD")
    names = output("git", "diff", "--no-renames", "--name-only", "-z", merge_base).split("\0")
    names += output("git", "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    before = {}
    for name in sorted(set(filter(None, names))):
        shown = subprocess.run(["git", "show", f"{merge_base}:{name}"], cwd=ROOT, capture_output=True, check=False)
        before[name] = None if shown.returncode else shown.stdout.decode(errors="replace")
    return before


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true", help="run every test instead of the affected ones")
    parser.add_argument(
        "--budget",
        type=float,
        default=BUDGET_MINUTES,
        help="minutes of tests to run, closest to the change first, when all would take longer; 0: no limit",
    )
    parser.add_argument("--base", default="origin/main", help="the change is everything since this ref")
    parser.add_argument("--tier", choices=("all", "unit"), default="all", help="unit: no database tests")
    parser.add_argument("pytest", nargs="*", help="after --: tests to run instead, and other pytest arguments")
    options = parser.parse_args()
    started = time.monotonic()
    cpus, total = docker_limits()
    workers, reason = worker_count(cpus, free_gib(total), os.cpu_count() or 1, busy_cores())
    print(f"At most {workers} test workers: {reason}.", flush=True)
    project = Project(cpus, total)
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / f"{project.name}.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Tests are already running for this checkout.") from None
        container = project.start()
        project.copy_source(container)
        socket = project.serve()
        terminal = sys.stdout.isatty()

        def run(what: list[str]) -> int:
            command = ["docker", "exec", "-i", project.runner]
            command += ["python", "-S", "scripts/local_tests/server.py", "run", socket, "-m", "scripts.local_tests.run"]
            command += [
                *what,
                *(["--terminal"] if terminal else []),
                "--tier",
                options.tier,
                "--workers",
                str(workers),
                "--state",
                STATE,
            ]
            command += ["--started", f"{time.monotonic() - started:.2f}", "--", *options.pytest]
            # The run stops when this pipe closes: on an interrupt here, and by itself when this process dies. The new
            # session keeps Ctrl-C and a closed terminal from ending Docker's client before the run has cleaned up.
            with subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True) as client:
                assert client.stdin
                while True:
                    try:
                        return client.wait()
                    except KeyboardInterrupt:
                        client.stdin.close()

        if options.all:
            return run(["--all"])
        change = changed_files(options.base)
        limit = ["--budget", str(options.budget)]
        code = run([*limit, *project.copy_choice_inputs(change)])
        if code == MAP_REFUSED:
            code = run([*limit, *project.copy_choice_inputs(change, check_now=True)])
        return code


if __name__ == "__main__":
    sys.exit(main())
