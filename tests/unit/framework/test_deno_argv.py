from __future__ import annotations

import pytest

from framework.tools.sandbox.deno_argv import build_deno_run_argv
from tests.fixtures.process_settings import configure_process_settings


def test_build_deno_run_argv_uses_deny_net_by_default(tmp_path) -> None:
    bundle_dir = str(tmp_path)
    argv = build_deno_run_argv(bundle_dir=bundle_dir, network_allowlist=(), daemon=False)
    assert "--deny-net" in argv
    assert f"--allow-read={bundle_dir}" in argv
    assert "--deny-write" in argv
    assert "--deny-import" in argv
    assert "--no-remote" in argv
    assert "--no-npm" in argv
    assert not any(arg.startswith("--allow-write") for arg in argv)
    assert "--daemon" not in argv


def test_require_deno_executable_uses_configured_path(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    deno_bin = tmp_path / "deno"
    deno_bin.write_text("", encoding="utf-8")
    configure_process_settings(monkeypatch, AGENTFLOW_DENO_PATH=str(deno_bin))

    from framework.tools.sandbox.deno_argv import require_deno_executable

    assert require_deno_executable() == str(deno_bin)


def test_require_deno_executable_raises_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_process_settings(monkeypatch, AGENTFLOW_DENO_PATH="/tmp/does-not-exist-deno")

    from framework.tools.sandbox.deno_argv import require_deno_executable

    with pytest.raises(FileNotFoundError, match="AGENTFLOW_DENO_PATH"):
        require_deno_executable()


def test_build_deno_run_argv_allowlists_hosts(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    configure_process_settings(monkeypatch, AGENTFLOW_SANDBOX_RUNNER_ENTRY="/opt/agentflow/runner/main.ts")
    bundle_dir = str(tmp_path)
    (tmp_path / "deno.json").write_text('{"imports": {}}', encoding="utf-8")
    argv = build_deno_run_argv(
        bundle_dir=bundle_dir,
        network_allowlist=["api.example.com", "api.other.com"],
        daemon=True,
    )
    assert "--deny-net" in argv
    assert not any(argument.startswith("--allow-net") for argument in argv)
    config_index = argv.index("--config")
    runner_index = argv.index("/opt/agentflow/runner/main.ts")
    assert config_index < runner_index
    assert argv[config_index + 1] == str(tmp_path / "deno.json")
    assert "--daemon" in argv
    assert "--bundle-dir" in argv
    assert bundle_dir in argv
