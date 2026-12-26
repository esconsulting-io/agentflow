"""Exercise the shipped authoring command and run a generated project's own checks offline."""

from importlib.metadata import EntryPoint
import os
import subprocess
import sys
import tomllib

from dotenv import dotenv_values
import pytest

from agentflow_core.core_paths import REPO_ROOT
from tests.fixtures.fast_child import run_fast_child

TEMPLATES = "agentflow_core/extensions/scaffold/templates"


def _new(monkeypatch, *args):
    # The local test runner uses --no-install-project, so resolve the console entry point from this checkout.
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    command = EntryPoint("agentflow", project["scripts"]["agentflow"], "console_scripts").load()
    monkeypatch.setattr(sys, "argv", ["agentflow", "extension", "new", *args])
    command()


def test_generated_extension_installs_and_passes_its_checks(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    core = tmp_path / "core"
    core.mkdir()
    (core / "pyproject.toml").symlink_to(REPO_ROOT / "pyproject.toml")
    (core / "agentflow_core").symlink_to(REPO_ROOT / "agentflow_core", target_is_directory=True)
    local = core / ".env.local"
    local.write_text("AGENTFLOW_EXTENSION_MODULES=existing.extension\nPYTHONPATH=/existing\nOTHER=keep\n")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Extension test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.org")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    _new(
        monkeypatch,
        "acme",
        "--no-input",
        "--skill",
        "--artifact",
        "--kb",
        "--git",
        "--link",
        "--display-name",
        'The "Welcome" Desk',
        "--icon",
        "book",
        "--core-path",
        str(core),
    )
    project = tmp_path / "acme-extension"
    assert dotenv_values(local) == {
        "OTHER": "keep",
        "AGENTFLOW_EXTENSION_MODULES": "existing.extension,acme_extension.extension",
        "PYTHONPATH": f"/existing{os.pathsep}{project}",
    }
    assert "gh repo create acme-extension" in capsys.readouterr().out
    assert subprocess.check_output(["git", "rev-list", "--count", "HEAD"], cwd=project, text=True).strip() == "1"

    # Build a non-editable wheel without downloading another copy of the entire runtime.
    installed = tmp_path / "installed"
    build = subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--offline",
            "--no-build-isolation",
            "--no-deps",
            "--target",
            str(installed),
            str(project),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert build.returncode == 0, f"Check {TEMPLATES}/pyproject.toml.j2\n{build.stderr}"
    # Outside the project, only the installed package can supply the content to check_extension.
    result = run_fast_child(
        "-m",
        "pytest",
        "-q",
        "--import-mode=importlib",
        str(project / "tests"),
        cwd=tmp_path,
        cold=True,
        warm=False,
        timeout=120,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(installed), str(REPO_ROOT))),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
    )
    assert result.returncode == 0, f"Update {TEMPLATES} for the current extension API\n{result.stdout}\n{result.stderr}"
    assert "4 passed" in result.stdout, f"Expected a test for each feature in {TEMPLATES}\n{result.stdout}"


def test_new_rejects_nonempty_directory_before_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "acme-extension"
    project.mkdir()
    (project / ".keep").touch()
    with pytest.raises(SystemExit) as error:
        _new(monkeypatch, "acme")
    assert error.value.code == 2
    assert "Refusing to overwrite" in capsys.readouterr().err
    assert list(project.iterdir()) == [project / ".keep"]


def test_prompt_rejects_unknown_icon_before_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    answers = iter(["Welcome", "CHAT"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    with pytest.raises(SystemExit) as error:
        _new(monkeypatch, "acme")
    assert error.value.code == 2
    assert "Unknown icon" in capsys.readouterr().err
    assert not (tmp_path / "acme-extension").exists()
