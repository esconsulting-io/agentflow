#!/usr/bin/env python3
"""Local AgentFlow deployment diagnostics."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDER_VALUES = {"", "xxx", "your_openai_api_key_here", "replace-me", "changeme"}


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    message: str
    required: bool = True


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple dotenv file without importing the application stack."""
    values: dict[str, str] = {}
    if not path.exists():
        return values

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key:
            values[key] = value
    return values


def merged_env(env_file: Path) -> dict[str, str]:
    values = dict(os.environ)
    values.update(parse_env_file(env_file))
    return values


def is_placeholder(value: str | None) -> bool:
    return (value or "").strip().lower() in PLACEHOLDER_VALUES


def check_command(name: str, command: list[str], *, required: bool = True) -> Check:
    executable = shutil.which(command[0])
    if not executable:
        return Check(name, False, f"{command[0]} is not on PATH", required=required)
    try:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10)
    except (subprocess.SubprocessError, OSError) as exc:
        return Check(name, False, f"{' '.join(command)} failed: {exc}", required=required)
    return Check(name, True, f"{' '.join(command)} is available", required=required)


def check_docker_compose() -> Check:
    if shutil.which("docker"):
        try:
            subprocess.run(
                ["docker", "compose", "version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=10,
            )
        except (subprocess.SubprocessError, OSError):
            pass
        else:
            return Check("Docker Compose", True, "docker compose v2 is available", required=False)
    if shutil.which("docker-compose"):
        return Check("Docker Compose", True, "legacy docker-compose is available", required=False)
    return Check("Docker Compose", False, "install Docker Compose v2 or legacy docker-compose", required=False)


def check_podcast_audio_backend() -> Check:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return Check("Podcast audio backend", True, f"system ffmpeg is available at {system_ffmpeg}", required=False)
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
    except ImportError:
        return Check(
            "Podcast audio backend",
            False,
            "ffmpeg is not on PATH and imageio-ffmpeg is not installed",
            required=False,
        )
    try:
        ffmpeg_exe = get_ffmpeg_exe()
        subprocess.run(
            [ffmpeg_exe, "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return Check("Podcast audio backend", False, f"bundled ffmpeg failed: {exc}", required=False)
    return Check("Podcast audio backend", True, f"bundled ffmpeg is available at {ffmpeg_exe}", required=False)


def check_env(env: dict[str, str], env_file: Path) -> list[Check]:
    checks: list[Check] = []

    checks.append(
        Check(
            ".env file",
            env_file.exists(),
            f"found {env_file}" if env_file.exists() else f"{env_file} is missing; copy .env.sample to .env",
        )
    )

    openai_key = env.get("OPENAI_API_KEY")
    checks.append(
        Check(
            "OPENAI_API_KEY",
            not is_placeholder(openai_key),
            "configured" if not is_placeholder(openai_key) else "set a real provider key before LLM-backed calls",
        )
    )

    allow_no_db = env.get("AGENTFLOW_ALLOW_NO_DATABASE", "").lower() in {"1", "true", "yes", "on"}
    database_url = env.get("DATABASE_URL")
    checks.append(
        Check(
            "DATABASE_URL",
            bool(database_url) or allow_no_db,
            "configured"
            if database_url
            else "missing; set DATABASE_URL or AGENTFLOW_ALLOW_NO_DATABASE=true for health/docs-only mode",
        )
    )

    if database_url:
        checks.append(check_database_url_consistency(database_url, env))

    if env.get("DEV_AUTH_BYPASS", "").lower() in {"1", "true", "yes", "on"}:
        environment = env.get("ENVIRONMENT", "development").lower()
        checks.append(
            Check(
                "DEV_AUTH_BYPASS",
                environment in {"dev", "dev-next", "development", "test", "testing", "local", "staging"},
                f"enabled in ENVIRONMENT={environment!r}",
            )
        )

    return checks


def check_database_url_consistency(database_url: str, env: dict[str, str]) -> Check:
    parsed = urlparse(database_url)
    expected_db = env.get("POSTGRES_DB") or "agentflow"
    expected_user = env.get("POSTGRES_USER") or "postgres"
    expected_password = env.get("POSTGRES_PASSWORD") or "postgres"
    db_name = (parsed.path or "").lstrip("/")
    mismatches: list[str] = []

    if db_name and db_name != expected_db:
        mismatches.append(f"db={db_name!r} differs from POSTGRES_DB={expected_db!r}")
    if parsed.username and parsed.username != expected_user:
        mismatches.append(f"user={parsed.username!r} differs from POSTGRES_USER={expected_user!r}")
    if parsed.password and parsed.password != expected_password:
        mismatches.append("password differs from POSTGRES_PASSWORD")

    if mismatches:
        return Check("Database env consistency", False, "; ".join(mismatches), required=False)
    return Check("Database env consistency", True, "DATABASE_URL matches POSTGRES_* defaults", required=False)


def http_probe(base_url: str, path: str, timeout: float) -> Check:
    # `--base-url` is operator-controlled, but `urlopen` accepts `file://`,
    # `ftp://`, etc. — restrict to HTTP(S) and require a non-empty host so a
    # typo or hostile alias can't redirect the probe to a local file or
    # arbitrary scheme handler.
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"}:
        return Check(path, False, f"unsupported scheme {parsed.scheme!r}", required=path == "/health")
    if not parsed.hostname:
        return Check(path, False, "base URL missing hostname", required=path == "/health")
    url = f"{base_url.rstrip('/')}{path}"
    try:
        with urlopen(url, timeout=timeout) as response:  # noqa: S310 - scheme + host validated above.
            ok = 200 <= response.status < 300
            return Check(path, ok, f"HTTP {response.status}", required=path == "/health")
    except HTTPError as exc:
        return Check(path, False, f"HTTP {exc.code}", required=path == "/health")
    except URLError as exc:
        return Check(path, False, f"not reachable: {exc.reason}", required=False)
    except OSError as exc:
        return Check(path, False, f"not reachable: {exc}", required=False)


def render(checks: list[Check]) -> int:
    failed_required = False
    for check in checks:
        marker = "OK" if check.ok else ("FAIL" if check.required else "WARN")
        print(f"[{marker}] {check.name}: {check.message}")
        failed_required = failed_required or (check.required and not check.ok)
    return 1 if failed_required else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000", help="AgentFlow base URL for probes")
    parser.add_argument("--env-file", default=str(PROJECT_ROOT / ".env"), help="Path to .env file")
    parser.add_argument("--no-http", action="store_true", help="Skip /health and /ready probes")
    args = parser.parse_args()

    env_file = Path(args.env_file)
    env = merged_env(env_file)

    checks = [
        check_command("uv", ["uv", "--version"]),
        check_command("Docker", ["docker", "--version"]),
        check_docker_compose(),
        check_podcast_audio_backend(),
    ]
    checks.extend(check_env(env, env_file))

    if not args.no_http:
        checks.append(http_probe(args.base_url, "/health", timeout=3))
        checks.append(http_probe(args.base_url, "/ready", timeout=3))

    return render(checks)


if __name__ == "__main__":
    sys.exit(main())
