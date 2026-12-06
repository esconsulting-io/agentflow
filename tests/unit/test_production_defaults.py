"""SEC-1: nothing labelled production enables a development convenience by default (roadmap A5)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
START_SCRIPT = REPO_ROOT / "docker" / "docker-start.sh"


def _service(name: str) -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"][name]


def _environment(service: dict) -> dict[str, str]:
    return dict(item.split("=", 1) for item in service["environment"])


def test_production_service_defaults_local_development_off_and_binds_loopback() -> None:
    service = _service("agentflow")

    assert _environment(service)["LOCAL_DEVELOPMENT"] == "${LOCAL_DEVELOPMENT:-false}"
    assert service["ports"] and all(port.startswith("127.0.0.1:") for port in service["ports"])


@pytest.mark.parametrize("name", ["redis", "postgres"])
def test_backing_services_publish_only_on_loopback(name: str) -> None:
    assert all(port.startswith("127.0.0.1:") for port in _service(name).get("ports", []))


def test_development_service_keeps_its_explicit_local_opt_in() -> None:
    assert _environment(_service("agentflow-dev"))["LOCAL_DEVELOPMENT"] == "${LOCAL_DEVELOPMENT:-true}"


def _run_script_function(env_file: Path, call: str, **env: str) -> subprocess.CompletedProcess[str]:
    script = f'source "{START_SCRIPT}"; ENV_FILE="{env_file}"; {call}'
    clean = {key: value for key, value in os.environ.items() if key != "LOCAL_DEVELOPMENT"}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**clean, **env}, check=False)


@pytest.mark.parametrize(("mode", "bypass"), [("start", "false"), ("dev", "true")])
def test_generated_env_enables_the_auth_bypass_only_for_dev(tmp_path: Path, mode: str, bypass: str) -> None:
    env_file = tmp_path / ".env"

    result = _run_script_function(env_file, f"create_env_file {mode}")

    assert result.returncode == 0, result.stderr
    assert f"\nDEV_AUTH_BYPASS={bypass}\n" in env_file.read_text(encoding="utf-8")


def test_start_refuses_an_env_with_the_auth_bypass_unless_opted_in(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DEV_AUTH_BYPASS=true\n", encoding="utf-8")

    refused = _run_script_function(env_file, "check_production_auth")
    opted_in = _run_script_function(env_file, "check_production_auth", LOCAL_DEVELOPMENT="true")

    assert refused.returncode == 1
    assert "production mode refuses" in refused.stdout
    assert opted_in.returncode == 0, opted_in.stdout


def test_start_accepts_an_env_without_the_auth_bypass(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# DEV_AUTH_BYPASS=true\nDEV_AUTH_BYPASS=false\n", encoding="utf-8")

    assert _run_script_function(env_file, "check_production_auth").returncode == 0
