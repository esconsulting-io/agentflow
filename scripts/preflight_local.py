"""Local bindings for the commands in ci/checks.toml. All state belongs to a disposable clone."""

from __future__ import annotations

from contextlib import ExitStack
import errno
import os
from pathlib import Path
import platform
import secrets
import signal
import socket
import subprocess
from threading import Event, Lock
import time
from typing import BinaryIO

from preflight_capacity import Allocation, ceiling
from preflight_trace import span

BASH = ["bash", "-eo", "pipefail", "-c"]
# Relative paths in the Compose files start at the repository root, the working directory of every call.
LOCAL_COMPOSE = ["docker", "compose", "--project-directory", ".", "-f", "docker/compose.local.yml"]
COMPOSE = [*LOCAL_COMPOSE, "-f", "ci/preflight.compose.yml"]
CI_DB = "postgresql://agentflow:agentflow@localhost:5432"
CI_REDIS = "redis://localhost:6379"
TEST_ENV = {
    "OPENAI_API_KEY": "dummy-openai-key-for-testing",
    "REDIS_PORT_BASE": "6400",
    "CI_COVERAGE_ARGS": "-p scripts.changed_coverage_plugin",
}
SERVICE_ENV = {
    "DATABASE_URL": CI_DB.replace("postgresql:", "postgresql+asyncpg:") + "/postgres",
    "REDIS_URL": CI_REDIS + "/0",
    "BUDGET_TEST_REDIS_URL": CI_REDIS + "/1",
    "PROVIDER_ACCOUNTING_TEST_REDIS_URL": CI_REDIS + "/0",
}


class ChecksImage(ExitStack):
    """One immutable checks image per schedule, removed after the last project exits."""

    def __init__(self):
        super().__init__()
        self.lock = Lock()
        self.tag = None

    def get(self, local):
        with self.lock:
            if self.tag is None:
                if local.cancelled.is_set():
                    raise InterruptedError("Preflight cancelled")
                self.tag = local.build("checks", owner=self)
            return self.tag


class LocalRun(ExitStack):
    def __init__(self, root: Path, head: str, setup: list[dict], allocation: Allocation, cancelled: Event):
        super().__init__()
        self.allocation = allocation
        self.cancelled = cancelled
        self.root = root
        self.temp = root.parent
        self.setup = {s["name"]: s["command"] for s in setup if "name" in s}
        self.project = self.temp.name.lower().replace("_", "-")
        # Do not forward developer service URLs, provider keys or pytest flags.
        self.env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "LANG", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT")
            if k in os.environ
        }
        self.profile = os.getenv("PREFLIGHT_PROFILE") == "1"
        if self.profile:
            for key in ("UV_CACHE_DIR", "BUILDX_BUILDER"):
                if key in os.environ:
                    self.env[key] = os.environ[key]
        self.env.update(
            **allocation.environment(),
            TMPDIR=str(self.temp),
            BASE_REF="main",
            HEAD_SHA=head,
            ALLOW="false",
            RUNNER_TEMP=str(self.temp),
            GITHUB_STEP_SUMMARY=str(self.temp / "summary"),
            PLATFORM_LLM_API_KEY_SOURCE="environment",
            COMPOSE_PROJECT_NAME=self.project,
        )
        self.versions = {
            "python": platform.python_version(),
            "uv": self.read(["uv", "--version"]),
            "postgres": None,
            "redis": None,
        }
        self.synced = set()
        self.checks_image: ChecksImage | None = None
        self.collect_profiles = True
        self.coverage = False
        self.ready = False
        self.started = False
        self.status = {}
        self.plans = {}
        # User and system time of finished host commands. Containers and image builds are not their children.
        self.cpu_seconds = 0.0
        self.log: BinaryIO

    def __exit__(self, *args):
        with span("teardown", "services"):
            return super().__exit__(*args)

    def read(self, args):
        return subprocess.check_output(args, cwd=self.root, env=self.env, text=True).strip()

    def port(self, *, udp=False) -> str:
        # Hold the opposite protocol below the ephemeral range until teardown.
        # Other preflights probe both, even before the real listener starts.
        for _ in range(50):
            port = 12000 + secrets.randbelow(20000)
            address = ("127.0.0.1", port)
            reservation = socket.socket(type=socket.SOCK_STREAM if udp else socket.SOCK_DGRAM)
            try:
                reservation.bind(address)
                with socket.socket(type=socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as probe:
                    probe.bind(address)
            except OSError as exc:
                reservation.close()
                if exc.errno != errno.EADDRINUSE:
                    raise
                continue
            self.callback(reservation.close)
            return str(port)
        raise OSError("Could not reserve a free loopback port")

    def call(self, args, *, check=True, env=None, cleanup=False):
        with subprocess.Popen(
            args,
            cwd=self.root,
            env={**self.env, **(env or {})},
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as process:
            while process.returncode is None:
                pid, status, usage = os.wait4(process.pid, os.WNOHANG)
                if pid:
                    process.returncode = os.waitstatus_to_exitcode(status)
                    self.cpu_seconds += usage.ru_utime + usage.ru_stime
                elif self.cancelled.is_set() and not cleanup:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                    raise InterruptedError("Preflight cancelled")
                else:
                    time.sleep(0.05)
            if check and process.returncode:
                raise subprocess.CalledProcessError(process.returncode, args)
            return process.returncode

    def sync(self, path, name, command, env=None):
        if path not in self.synced:
            with span("setup", name):
                self.call(command, env=env)
            self.synced.add(path)

    def host(self, name, command, env):
        venv = self.root / ".venv"
        if name == "cold-imports":
            command += f" --jobs {min(self.allocation.cpus, max(1, self.allocation.gib // 2))}"
        if name in ("no-vendors", "health"):
            slim = self.temp / "slim"
            self.sync(slim, "slim", [*BASH, self.setup["slim"]], {"UV_PROJECT_ENVIRONMENT": str(slim)})
            if name == "health":
                compose = [*LOCAL_COMPOSE, "-p", self.project + "-slim"]
                env["AGENTFLOW_LOCAL_REDIS_PORT"] = "0"
                try:
                    with span("setup", "health"):
                        self.call([*compose, "up", "-d", "--wait", "redis"], env=env)
                    address = self.read([*compose, "port", "redis", "6379"])
                    env["REDIS_URL"] = f"redis://{address}/0"
                    self.versions["redis"] = self.read([*compose, "exec", "-T", "redis", "redis-server", "--version"])
                    command = command.replace("8000", self.port()).replace(
                        "2>&1 &", "2>&1 &\npid=$!; trap 'kill $pid 2>/dev/null || true' EXIT"
                    )
                    return self.call([*BASH, command.replace(".venv/", f'"{slim}"/')], env=env, check=False)
                finally:
                    with span("teardown", "health"):
                        self.call([*compose, "down", "-v"], env=env, cleanup=True)
            command = command.replace(".venv/", f'"{slim}"/')
        elif name == "first-chat":
            return self.quickstart(command)
        elif name == "checkout-budget":
            env.update(
                zip(
                    ("LOAD_PG_PORT", "LOAD_REDIS_PORT", "LOAD_API_PORT", "LOAD_STUB_PORT"),
                    (self.port() for _ in range(4)),
                    strict=True,
                )
            )
            env["LOAD_STATSD_PORT"] = self.port(udp=True)
        elif name == "cold-imports" and platform.system() == "Darwin":
            # macOS strips DYLD_* when launching uv. Let uv set the search
            # path in its Python child so WeasyPrint can load Homebrew Pango.
            libraries = self.temp / "parser-libraries"
            libraries.write_text("DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib:/usr/lib\n")
            env["UV_ENV_FILE"] = str(libraries)
        if name not in ("no-vendors", "health", "migration-lock", "lock"):
            self.sync(venv, "host", ["uv", "sync", "--locked"])
        env["PATH"] = f"{venv}/bin:{self.env['PATH']}"
        command = command.replace("/tmp/agentflow-pyright.json", '"$RUNNER_TEMP/agentflow-pyright.json"')
        command = command.replace(
            "${{ github.event.pull_request.base.sha }}", self.read(["git", "rev-parse", "origin/main"])
        )
        command = command.replace("${{ github.event.pull_request.head.sha }}", self.env["HEAD_SHA"])
        return self.call([*BASH, command], check=False, env=env)

    def quickstart(self, command):
        project = self.project + "-quickstart"
        env = {
            "COMPOSE_PROJECT_NAME": project,
            "COMPOSE_FILE": "docker-compose.yml:ci/quickstart.compose.yml",
            "QUICKSTART_CONTAINER": project + "-dev",
            "PLATFORM_LLM_API_KEY_SOURCE": "",
        }
        try:
            return self.call([*BASH, command], env=env, check=False)
        finally:
            with span("teardown", "quickstart"):
                self.call(
                    ["docker", "compose", "--profile", "*", "down", "-v", "--rmi", "local"],
                    env=env,
                    cleanup=True,
                )

    def build(self, target, *, owner=None):
        dockerfile = self.temp / "Dockerfile"
        dockerfile.write_text(
            (self.root / "Dockerfile").read_text() + "\n" + (self.root / "ci/preflight.Dockerfile").read_text()
        )
        image = self.project + ":" + target
        args = ["docker", "build", "-f", str(dockerfile), "--target", target, "-t", image]
        if target != "checks":
            args.extend(["--platform", "linux/amd64"])
        if target != "scan":
            self.call(["make", "sugarbun-source"])
            args.extend(["--build-context", "sugarbun-source=.sugarbun-source"])
            args.extend(["--build-arg", "CARGO_BUILD_JOBS"])
        self.call([*args, "."])
        cleanup = self if owner is None else owner
        cleanup.callback(subprocess.run, ["docker", "image", "rm", image], stdout=subprocess.DEVNULL, check=True)
        return image

    def linux(self, command, env=None, *, check=True):
        args = [*COMPOSE, "exec", "-T"]
        env = {**self.allocation.environment(), **(env or {})}
        for key, value in env.items():
            args.extend(["-e", f"{key}={value}"])
        return self.call([*args, "runner", *BASH, command], check=check)

    def provision(self):
        if self.started:
            raise ValueError("Linux test environment setup failed. See the first Linux check log.")
        self.started = True
        self.env["PREFLIGHT_RUNNER_GIB"] = str(max(1, self.allocation.gib - 3))
        self.env["PREFLIGHT_IMAGE"] = self.checks_image.get(self) if self.checks_image else self.build("checks")
        self.callback(
            subprocess.run, [*COMPOSE, "--profile", "stack", "down", "-v"], env=self.env, cwd=self.root, check=True
        )
        self.call(["make", "local", "LOCAL_STORAGE_ONLY=1", "LOCAL_OVERRIDE=-f ci/preflight.compose.yml"])
        # Host checks leave platform-specific binaries and pytest bytecode behind.
        # Restore the same detached merge into Linux with its own writable index.
        self.linux("cp -R /source.git .git && git restore --source=HEAD --staged --worktree -- .")
        for service, program in (("postgres", "postgres"), ("redis", "redis-server")):
            self.versions[service] = self.read([*COMPOSE, "exec", "-T", service, program, "--version"])
        self.versions.update(
            python=self.read([*COMPOSE, "exec", "-T", "runner", "python", "--version"]),
            uv=self.read([*COMPOSE, "exec", "-T", "runner", "uv", "--version"]),
        )
        self.call([*COMPOSE, "exec", "-T", "postgres", "createdb", "-U", "agentflow", "schema_drift"])
        self.linux("make test-env")
        self.linux("uv run python -c 'from agentflow_core.utils.token_count import fixed_tokenizer; fixed_tokenizer()'")
        if self.profile and self.collect_profiles:
            self.linux("mkdir /tmp/profiles")
            plugin = Path(__file__).with_name("preflight_pytest.py")
            self.call([*COMPOSE, "cp", str(plugin), "runner:/tmp/preflight_pytest.py"])
            self.callback(
                subprocess.run,
                [*COMPOSE, "cp", "runner:/tmp/profiles", str(Path.cwd() / ".preflight/profiles")],
                env=self.env,
                cwd=self.root,
                check=True,
            )
        self.ready = True

    def partitioned(self, name, command, env, partitions):
        reports = env["CI_REPORT_DIR"]
        tier = env["CI_TEST_SHARD"].upper()
        directories = [f"{reports}-{i}" for i in range(partitions)] if partitions > 1 else [reports]
        codes = []
        for index, directory in enumerate(directories):
            partition = {
                **env,
                f"CI_{tier}_SHARD_INDEX": str(index),
                f"CI_{tier}_SHARD_TOTAL": str(partitions),
                "CI_REPORT_DIR": directory,
                "COVERAGE_FILE": f"{directory}/.coverage",
            }
            with span("partition", name, index=index, workers=int(env["WORKERS"])):
                codes.append(self.linux(command, partition, check=False))

        with span("reports", name):
            self.linux(f"python -I scripts/preflight_partitions.py {tier} {' '.join(directories)}")
            if partitions > 1:
                junit = " ".join(f"{directory}/pytest-junit.xml" for directory in directories)
                coverage = " ".join(f"{directory}/.coverage" for directory in directories)
                self.linux(f"python -I scripts/merge_ci_junit.py --output {reports}/pytest-junit.xml {junit}")
                self.linux(f"python -m coverage combine --keep --data-file={reports}/.coverage {coverage}")
        return next((code for code in codes if code), 0)

    def reports(self):
        # The shape of hosted CI's downloaded artifacts: one unit report and one directory per integration shard.
        partitions = self.plans["integration"][1]
        shards = [f"integration-{i}" for i in range(partitions)] if partitions > 1 else ["integration"]
        artifacts = {"unit": "unit", **{f"integration-{i}": shard for i, shard in enumerate(shards, 1)}}
        self.linux(
            "mkdir -p test-reports/shards\n"
            + "\n".join(
                f"cp -R test-reports/{source} test-reports/shards/ci-test-reports-{name}"
                for name, source in artifacts.items()
            )
        )
        self.linux(self.setup["merge"])
        # Full mode always runs both test jobs.
        self.status["MERGE_RESULT"] = self.status["DECISION_RESULT"] = "success"
        self.linux("test -s test-reports/unit/.coverage && test -s test-reports/integration/.coverage")
        self.linux(self.setup["coverage"])
        self.linux("test -s lcov.info")
        self.call([*COMPOSE, "cp", "runner:/app/lcov.info", str(self.root / "lcov.info")])
        # Bugspray rejects a receipt whose report names no file: a change without product code has no coverage.
        self.coverage = "SF:" in (self.root / "lcov.info").read_text()

    def tests(self, check):
        if not self.ready:
            with span("setup", "linux"):
                self.provision()
        name = check["name"]
        command = check["command"]
        # Unit tests inspect unconfigured settings, including the Redis default.
        env = TEST_ENV.copy()
        if name in ("unit", "integration", "changed"):
            workers_count, partitions = self.plans[name] = self.allocation.pytest_plan(check)
            env["WORKERS"] = str(workers_count)
            # -n 0 avoids an xdist controller and uses the project's dedicated Redis.
            if workers_count == 1:
                command = command.replace('-n "$WORKERS"', "-n 0").replace("-n $WORKERS", "-n 0")

        if self.profile and name in ("unit", "integration", "changed"):
            env.update(PYTHONPATH="/app:/tmp", PYTEST_PLUGINS="preflight_pytest", PREFLIGHT_PROFILES="/tmp/profiles")
        if check["services"] != "none":
            env.update(SERVICE_ENV)
        env.update(check.get("env", {}))
        if name in ("migrate", "schema-drift"):
            env.update(
                TENANT="schema_drift", DATABASE_URL=env["DATABASE_URL"].removesuffix("/postgres") + "/schema_drift"
            )
        if name in ("integration", "changed") and workers_count > 1:
            env["CI_REDIS_WORKER_PORT_BASE"] = env["REDIS_PORT_BASE"]
            # The image already includes redis-cli and redis-server.
            workers = self.setup["workers"].splitlines()
            with span("setup", "workers", workers=int(env["WORKERS"])):
                self.linux("\n".join(line for line in workers if not line.startswith("docker cp ")), env)
        if name in ("unit", "integration"):
            command = (
                'ci_tests() { make test-ci-local CI_TEST_ARGS="$* --max-worker-restart=0 '
                '-p scripts.preflight_partitions"; }\n'
                + command.replace("uv run bash scripts/run_ci_tests.sh", "ci_tests")
            )
        if name == "diff-coverage":
            with span("reports", "coverage"):
                self.reports()
        if name == "shards":
            env.update(self.status)
        if name == "mutations":
            env["WORKERS"] = str(ceiling("PREFLIGHT_MUTATIONS_WORKERS", self.allocation.workers))
            total = check["shards"]
            command = command.replace("${{ matrix.shard_number }}", "all").replace(
                "${{ strategy.job-total }}", str(total)
            )
            return self.linux(command, env, check=False)
        if "suites" in check:
            env.update(
                PREFLIGHT_SUITE_REPORTS="1", SUITES=" ".join(check["suites"]), HARNESS="/app", SUITE_APP_DIR="/app"
            )
            if check["stack"]:
                with span("setup", "stack"):
                    self.call([*COMPOSE, "--profile", "stack", "up", "-d", "storage"])
                    self.call([*COMPOSE, "--profile", "stack", "run", "--rm", "site"])
                env.update(
                    E2E_PUBLIC_SITE_HOST="11.22.33.44",
                    E2E_APP_DIR="/app",
                    E2E_STACKS="1",
                    E2E_BOOT_TIMEOUT="270",
                    E2E_S3_ENDPOINT_URL="http://127.0.0.1:4566",
                )
            else:
                env.update(
                    TENANT="agentflow",
                    DATABASE_URL=env["DATABASE_URL"].removesuffix("/postgres") + "/agentflow",
                    BUDGET_TEST_DATABASE_URL=CI_DB + "/agentflow",
                    RUNTIME_SESSION_TEST_DATABASE_URL=CI_DB + "/agentflow",
                    DEV_AUTH_BYPASS="true",
                    LOCAL_DEVELOPMENT="true",
                )
                with span("setup", "tenant"):
                    self.linux(self.setup["tenant"], env)
        if name in ("unit", "integration"):
            code = self.partitioned(name, command, env, partitions)
        else:
            with span("linux", name, workers=int(env["WORKERS"]) if name in ("changed", "unit") else 1):
                code = self.linux(command, env, check=False)
        if "suites" in check:
            reports = self.reports
            reports.mkdir(exist_ok=True)
            for suite in check["suites"]:
                if self.call([*COMPOSE, "cp", f"runner:/app/test-reports/{suite}", str(reports)], check=False):
                    code = 1
        if name in ("unit", "integration"):
            self.status[name.upper() + "_RESULT"] = "failure" if code else "success"
        return code

    def execute(self, check, stream):
        self.log = stream
        name = check["name"]
        env = check.get("env", {}).copy()
        command = check["command"]
        if check.get("runner") == "package":
            env["GITHUB_WORKSPACE"] = str(self.root)
            if name == "package-runtime":
                command = 'cd "$RUNNER_TEMP"\n' + command
            if name == "package-source":
                env["PYTHONPATH"] = str(self.root)
            return self.call([*BASH, command], env=env, check=False)
        if check.get("runner") == "amd64":
            with span("setup", "amd64"):
                image = self.build("scan" if name == "secrets" else "wheel")
            args = ["docker", "run", "--rm", "--platform", "linux/amd64", "-e", "RUNNER_TEMP=/tmp"]
            if name == "secrets":
                args.extend(["-v", f"{self.root}:/app:ro", "-w", "/app"])
            for key, value in env.items():
                args.extend(["-e", f"{key}={value}"])
            args.extend(
                ["--name", self.project, "--cpus", str(self.allocation.cpus), "--memory", f"{self.allocation.gib}g"]
            )
            try:
                return self.call([*args, image, *BASH, command], check=False)
            finally:
                if self.cancelled.is_set():
                    subprocess.run(["docker", "rm", "-f", self.project], check=False)
        if check.get("runner") == "linux":
            return self.tests(check)
        return self.host(name, command, env)
