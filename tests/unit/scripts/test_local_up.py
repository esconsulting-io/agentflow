"""`make up` must wire the web app to the chosen API port and leave no process behind when it stops."""

import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

REPO = Path(__file__).resolve().parents[3]

API = """
import os

async def app(scope, receive, send):
    if scope["type"] == "http":
        if scope["path"] == "/crash":
            os._exit(7)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
"""

# Like pnpm, this starts the server as a child process and exits on SIGTERM without waiting for it.
PNPM = """#!/bin/sh
printf '%s' "$AGENTFLOW_LOCAL_API_URL" > api-url
port=$3
"{python}" -m http.server "$port" --bind 127.0.0.1 &
wait
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _listening(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _executable(path: Path, text: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def checkout(tmp_path):
    """The real launchers and Uvicorn, with stand-ins for Docker, migrations, the Core app and Vite."""
    (tmp_path / "scripts").mkdir()
    for name in ("local_up.py", "local_dev.py"):
        shutil.copy(REPO / "scripts" / name, tmp_path / "scripts" / name)
    (tmp_path / "agentflow_core/scripts").mkdir(parents=True)
    # Use real tenant validation alongside the stand-in app and migration scripts.
    (tmp_path / "agentflow_core/__init__.py").write_text(f"__path__.append({str(REPO / 'agentflow_core')!r})")
    (tmp_path / "agentflow_core/scripts/migrate_tenants.py").touch()
    (tmp_path / "agentflow_core/scripts/create_tenant_bucket.py").touch()
    (tmp_path / "agentflow_core/main.py").write_text(API)
    (tmp_path / "agentflow_core/config").mkdir()
    (tmp_path / "agentflow_core/config/uvicorn_logging.json").write_text('{"version": 1}')
    installed = tmp_path / "web/node_modules/.pnpm/lock.yaml"
    installed.parent.mkdir(parents=True)
    installed.write_text("lock")
    (tmp_path / "web/pnpm-lock.yaml").write_text("lock")
    (tmp_path / "web/package.json").write_text("{}")
    _executable(tmp_path / "bin/docker", "#!/bin/sh\n")
    _executable(tmp_path / "bin/node", "#!/bin/sh\n")
    _executable(tmp_path / "bin/pnpm", PNPM.replace("{python}", sys.executable))
    return tmp_path


def _choose_ports(checkout: Path, web_port: int | None = None) -> tuple[int, int]:
    api, web, postgres, redis, s3 = _free_port(), web_port or _free_port(), _free_port(), _free_port(), _free_port()
    (checkout / ".env.local").write_text(
        f"AGENTFLOW_LOCAL_API_PORT={api}\nAGENTFLOW_LOCAL_WEB_PORT={web}\n"
        f"AGENTFLOW_LOCAL_POSTGRES_PORT={postgres}\nAGENTFLOW_LOCAL_REDIS_PORT={redis}\n"
        f"AGENTFLOW_LOCAL_S3_PORT={s3}\n"
    )
    return api, web


def _wait_for_web(launcher: subprocess.Popen[str], web_port: int) -> None:
    deadline = time.monotonic() + 30
    while not _listening(web_port):
        assert launcher.poll() is None and time.monotonic() < deadline, "the web app never started"
        time.sleep(0.05)


def _launch(checkout: Path, *args: str, **env: str) -> subprocess.Popen[str]:
    base = {key: value for key, value in os.environ.items() if key not in {"GH_PACKAGES_TOKEN", "PYTHONPATH"}}
    return subprocess.Popen(
        [sys.executable, "-m", "scripts.local_up", *args],
        cwd=checkout,
        env={**base, "PYTHONPATH": str(checkout), "PATH": f"{checkout / 'bin'}:/usr/bin:/bin", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_web_uses_the_overridden_api_port_and_one_signal_stops_both(checkout, stop_signal):
    api_port, web_port = _choose_ports(checkout)
    launcher = _launch(checkout, AGENTFLOW_LOCAL_TENANT="blue-lab")
    try:
        _wait_for_web(launcher, web_port)
        assert _listening(api_port)
        assert (checkout / "web/api-url").read_text() == f"http://127.0.0.1:{api_port}"
    finally:
        launcher.send_signal(stop_signal)
        output, _ = launcher.communicate(timeout=30)

    assert launcher.returncode == 0, output
    assert "tenant blue-lab" in output
    assert (_listening(api_port), _listening(web_port)) == (False, False)


def test_api_exit_stops_the_web_app_and_reports_failure(checkout):
    api_port, web_port = _choose_ports(checkout)
    launcher = _launch(checkout)
    try:
        _wait_for_web(launcher, web_port)
        with pytest.raises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{api_port}/crash", timeout=10)
        launcher.wait(timeout=30)
    finally:
        launcher.terminate()
        output, _ = launcher.communicate(timeout=30)

    assert launcher.returncode == 1
    assert "API stopped with exit code 7" in output
    assert not _listening(web_port)


def test_busy_web_port_is_refused_before_anything_starts(checkout):
    with socket.create_server(("127.0.0.1", 0)) as other:
        _, web_port = _choose_ports(checkout, web_port=other.getsockname()[1])
        launcher = _launch(checkout)
        output, _ = launcher.communicate(timeout=30)

    assert launcher.returncode == 1
    assert output == (
        f"Port {web_port} for the web app is already in use. "
        "Stop what is using it, or set AGENTFLOW_LOCAL_WEB_PORT in .env.local.\n"
    )


@pytest.mark.parametrize("setting", ["AGENTFLOW_LOCAL_API_PORT=abc", "AGENTFLOW_LOCAL_WEB_PORT=70000"])
def test_invalid_port_setting_is_explained(checkout, setting):
    (checkout / ".env.local").write_text(f"{setting}\n")
    launcher = _launch(checkout)
    output, _ = launcher.communicate(timeout=30)

    assert launcher.returncode == 1
    assert output == (
        "Local ports must be integers between 1024 and 65535. "
        "Check the AGENTFLOW_LOCAL_*_PORT settings in .env.local.\n"
    )


def test_missing_web_install_needs_no_package_token(checkout):
    """The web app installs only public npm packages, so `make up` must not ask for a registry token."""
    (checkout / "web/node_modules/.pnpm/lock.yaml").unlink()

    launcher = _launch(checkout, "check")
    output, _ = launcher.communicate(timeout=30)

    assert (launcher.returncode, output) == (0, "")
