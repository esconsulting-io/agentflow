"""Run the local API and the web app together for `make up`; Ctrl-C stops both.

`check` runs before the Python environment exists, so this module imports only the standard library at the top.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import http.client
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
POLL_SECONDS = 0.5
# Longer than a normal API shutdown; an open chat stream can otherwise hold it up indefinitely.
STOP_SECONDS = 10


def web_is_installed() -> bool:
    """pnpm copies the lockfile here last, so an interrupted or outdated install does not match."""
    installed = WEB / "node_modules/.pnpm/lock.yaml"
    return installed.is_file() and installed.read_bytes() == (WEB / "pnpm-lock.yaml").read_bytes()


def missing_prerequisite() -> str | None:
    if not (WEB / "package.json").is_file():
        return "This checkout has no web/ directory. Use `make local` to run the API alone."
    if not shutil.which("docker"):
        return "Docker is not installed. Local PostgreSQL and Redis need Docker with Compose v2."
    if subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode:
        return "Docker Compose v2 is not installed. Check it with `docker compose version`."
    if subprocess.run(["docker", "info"], capture_output=True, check=False).returncode:
        return "Docker is not running, or you cannot access it. Check it with `docker info`."
    if not shutil.which("node"):
        version = (WEB / ".node-version").read_text().strip()
        return (
            f"Node.js is not installed. The web app needs it; web/.node-version names the tested version ({version})."
        )
    if not shutil.which("pnpm"):
        return "pnpm is not installed. Run `corepack enable pnpm` or `npm install --global pnpm@10`."
    if not web_is_installed() and not os.environ.get("GH_PACKAGES_TOKEN"):
        return (
            "GH_PACKAGES_TOKEN is not set. Installing the web app downloads the private Acorn UI packages from\n"
            "GitHub Packages. Create a classic GitHub token with the read:packages scope, from an account that can\n"
            "read the esconsulting-io packages, then run:\n\n"
            "  export GH_PACKAGES_TOKEN=<token>\n"
            "  make up"
        )
    return None


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def busy_port(env: dict[str, str], compose: list[str], api_port: int, web_port: int, local_s3: bool) -> str | None:
    wanted = [("AGENTFLOW_LOCAL_API_PORT", api_port, "the API"), ("AGENTFLOW_LOCAL_WEB_PORT", web_port, "the web app")]
    storage = [
        ("postgres", "5432", "AGENTFLOW_LOCAL_POSTGRES_PORT", "15432"),
        ("redis", "6379", "AGENTFLOW_LOCAL_REDIS_PORT", "16379"),
    ]
    if local_s3:
        storage.append(("s3", "7070", "AGENTFLOW_LOCAL_S3_PORT", "14566"))
    for service, container_port, setting, default in storage:
        port = env.get(setting, default)
        command = [*compose, "port", service, container_port]
        published = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, check=False).stdout
        if published.strip() != f"127.0.0.1:{port}":
            wanted.append((setting, int(port), service))
    for setting, port, purpose in wanted:
        if port_in_use(port):
            return (
                f"Port {port} for {purpose} is already in use. Stop what is using it, or set {setting} in .env.local."
            )
    return None


def api_is_ready(port: int) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/ready")
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


class Processes:
    """Child processes, each in its own session so that Ctrl-C reaches only this one and it can stop them all."""

    def __init__(self) -> None:
        self.stopping = threading.Event()
        self.running: dict[str, subprocess.Popen[bytes]] = {}
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, lambda *_: self.stopping.set())

    def start(self, name: str, command: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.running[name] = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, start_new_session=True
        )

    def wait_until(self, done: Callable[[], bool]) -> bool:
        """False when a stop was requested or a process ended first."""
        while not self.stopping.is_set():
            for name, process in self.running.items():
                if process.poll() is not None:
                    print(f"\n{name} stopped with exit code {process.returncode}. See its output above.", flush=True)
                    return False
            if done():
                return True
            self.stopping.wait(POLL_SECONDS)
        return False

    def install(self, command: list[str]) -> bool:
        self.start("Web install", command, WEB, dict(os.environ))
        process = self.running["Web install"]
        while process.poll() is None and not self.stopping.wait(POLL_SECONDS):
            pass
        if self.stopping.is_set():
            return False
        del self.running["Web install"]
        if process.returncode:
            print(
                "\nThe web install failed. A 401 or 403 from npm.pkg.github.com means that GH_PACKAGES_TOKEN is"
                "\ninvalid, lacks the read:packages scope, or belongs to an account without access to the packages.",
                flush=True,
            )
        return process.returncode == 0

    def stop(self) -> None:
        """Stop whole process groups: pnpm can exit before the Vite process it started."""
        groups = [process.pid for process in self.running.values()]
        deadline = time.monotonic() + STOP_SECONDS
        for group in groups:
            self._signal(group, signal.SIGTERM)
        while groups and time.monotonic() < deadline:
            for process in self.running.values():
                process.poll()
            groups = [group for group in groups if self._signal(group, 0)]
            time.sleep(0.05)
        for group in groups:
            self._signal(group, signal.SIGKILL)
        for process in self.running.values():
            process.wait()

    @staticmethod
    def _signal(group: int, number: int) -> bool:
        try:
            os.killpg(group, number)
        except (ProcessLookupError, PermissionError):  # macOS reports a group of exited processes as PermissionError.
            return False
        return True


def run() -> int:
    from scripts import local_dev  # Needs python-dotenv, which `check` runs without.

    try:
        env = local_dev.local_environment()
        web_setting = env.get("AGENTFLOW_LOCAL_WEB_PORT", "5173")
        local_dev.require_valid_port(web_setting)
    except ValueError as error:
        print(f"{error}. Check the AGENTFLOW_LOCAL_*_PORT settings in .env.local.", file=sys.stderr)
        return 1
    api_port, web_port = int(env.get("AGENTFLOW_LOCAL_API_PORT", "8001")), int(web_setting)
    local_s3 = local_dev.uses_local_s3(env)
    problem = busy_port(env, local_dev.compose_command(local_s3=local_s3), api_port, web_port, local_s3)
    if problem:
        print(problem, file=sys.stderr)
        return 1

    processes = Processes()
    try:
        if not web_is_installed():
            print("Installing the web app's packages...", flush=True)
            if not processes.install(["pnpm", "install", "--frozen-lockfile", "--config.engine-strict=true"]):
                return 0 if processes.stopping.is_set() else 1
        processes.start("API", [sys.executable, "scripts/local_dev.py"], ROOT, dict(os.environ))
        if processes.wait_until(lambda: api_is_ready(api_port)):
            web_command = ["pnpm", "dev:local", "--port", str(web_port), "--strictPort", "--clearScreen", "false"]
            api_url = f"http://127.0.0.1:{api_port}"
            processes.start("Web app", web_command, WEB, {**os.environ, "AGENTFLOW_LOCAL_API_URL": api_url})
            if processes.wait_until(lambda: port_in_use(web_port)):
                print(
                    f"\nAgentFlow is running (one installation, no sign-in)\n\n"
                    f"  Web  http://127.0.0.1:{web_port}\n"
                    f"  API  {api_url}\n\n"
                    "Chat needs a model provider key: set it in .env.local and restart, or use Model Access.\n"
                    "Ctrl-C stops both. `make local-stop` stops the storage containers and keeps their data.\n",
                    flush=True,
                )
                processes.wait_until(lambda: False)
        return 0 if processes.stopping.is_set() else 1
    finally:
        processes.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "check"), nargs="?", default="start")
    if parser.parse_args().action == "start":
        return run()
    problem = missing_prerequisite()
    if problem:
        print(problem, file=sys.stderr)
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
