"""Exercise the shipped authoring command and run a generated project's own checks offline."""

import difflib
from fnmatch import fnmatch
from importlib.metadata import EntryPoint
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

from dotenv import dotenv_values
import pytest

from agentflow_core.core_paths import REPO_ROOT
from tests.fixtures.fast_child import run_fast_child

TEMPLATES = "agentflow_core/extensions/scaffold/templates"
EXAMPLE = REPO_ROOT / "examples/hello_extension"
# The example's agent ID is persisted in tenant catalogs, so the comparison passes it to the scaffold.
EXAMPLE_COMMAND = (
    "hello",
    "--skill",
    "--artifact",
    "--kb",
    "--no-input",
    "--agent-id",
    "ed477293-5999-46eb-b650-d900103c595d",
)
ADDITION = "example addition"
ADDITION_BLOCK = re.compile(rf"(?:# |<!-- ){ADDITION}: (begin|end)(?: -->)?")


def _new(monkeypatch, *args):
    # The local test runner uses --no-install-project, so resolve the console entry point from this checkout.
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    command = EntryPoint("agentflow", project["scripts"]["agentflow"], "console_scripts").load()
    monkeypatch.setattr(sys, "argv", ["agentflow", "extension", "new", *args])
    command()


def _core(root: Path) -> Path:
    """A Core checkout at ``root`` for --core-path, so generated relative paths do not depend on the temp dir."""
    root.mkdir()
    (root / "pyproject.toml").symlink_to(REPO_ROOT / "pyproject.toml")
    (root / "agentflow_core").symlink_to(REPO_ROOT / "agentflow_core", target_is_directory=True)
    return root


def _split(relative: str, text: str) -> tuple[str, str]:
    """Separate a file into its generated lines and its marked example additions."""
    kept, added, inside = [], [], False
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if marker := ADDITION_BLOCK.fullmatch(line.strip()):
            assert (marker[1] == "begin") != inside, f"{relative}:{number} has an unmatched {ADDITION} marker"
            inside = marker[1] == "begin"
        else:
            (added if inside or line.rstrip().endswith(f"# {ADDITION}") else kept).append(line)
    assert not inside, f"{relative} has an unclosed {ADDITION} block"
    return "".join(kept), "".join(added)


def _files(root: Path) -> set[str]:
    # The generated .gitignore names the local build and test output to leave out.
    ignored = [line.rstrip("/") for line in (EXAMPLE / ".gitignore").read_text().splitlines() if line]
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
        and not any(fnmatch(part, pattern) for part in path.relative_to(root).parts for pattern in ignored)
    }


def test_hello_example_is_the_scaffold_plus_marked_additions(tmp_path, monkeypatch, capsys):
    core = _core(tmp_path / "core")
    (core / "examples").mkdir()
    monkeypatch.chdir(core / "examples")
    _new(monkeypatch, *EXAMPLE_COMMAND, "--core-path", str(core))
    capsys.readouterr()
    generated = core / "examples/hello-extension"
    fix = (
        f"examples/hello_extension must be `agentflow extension new {' '.join(EXAMPLE_COMMAND)}` plus marked "
        f"additions. Update the example after a change to {TEMPLATES}, or mark example-only lines with "
        f"`# {ADDITION}` or `{ADDITION}: begin`/`end` comments and list added files in its README."
    )
    listed = set(re.findall(r"^- `([^`]+)`", _split("README.md", (EXAMPLE / "README.md").read_text())[1], re.M))
    example, scaffold = _files(EXAMPLE), _files(generated)
    assert example - scaffold == listed, (
        f"{fix}\nUnlisted or missing additions: {sorted((example - scaffold) ^ listed)}"
    )
    assert not scaffold - example, f"{fix}\nMissing generated files: {sorted(scaffold - example)}"
    for relative in sorted(scaffold):
        expected = (generated / relative).read_text()
        actual = _split(relative, (EXAMPLE / relative).read_text())[0]
        diff = "".join(difflib.unified_diff(expected.splitlines(True), actual.splitlines(True), "scaffold", relative))
        assert not diff, f"{fix}\n{diff}"


@pytest.mark.parametrize(
    ("relative", "language", "section", "page"),
    [
        ("hello_extension/extension.py", "python", None, "docs/guides/extensions/hello-example.mdx"),
        ("hello_extension/agents.py", "python", None, "docs/guides/extensions/hello-example.mdx"),
        # The rest of pyproject.toml holds the Core version, which each Release PR moves on.
        ("pyproject.toml", "toml", "[tool.uv.build-backend]", "docs/guides/extensions/artifacts.mdx"),
        # result.names is in no release yet, so the generated test stays on the unpublished page.
        ("tests/test_extension.py", "python", None, "docs/extension-reference.md"),
    ],
)
def test_extension_reference_quotes_the_hello_example(relative, language, section, page):
    text = (EXAMPLE / relative).read_text()
    if section is not None:
        text = text[text.index(section) :].split("\n\n", 1)[0] + "\n"
    quoted = f"```{language}\n{text}```" in (REPO_ROOT / page).read_text()
    assert quoted, f"Quote examples/hello_extension/{relative} exactly in {page}"


def test_generated_extension_installs_and_passes_its_checks(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    core = _core(tmp_path / "core")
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
            "--no-cache",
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


@pytest.mark.parametrize("agent_id", ["ED477293-5999-46EB-B650-D900103C595D", "ed477293599946ebb650d900103c595d", "x"])
def test_new_rejects_a_noncanonical_agent_id_before_writing(tmp_path, monkeypatch, capsys, agent_id):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as error:
        _new(monkeypatch, "acme", "--no-input", "--agent-id", agent_id)
    assert error.value.code == 2
    assert "lowercase hyphenated UUID" in capsys.readouterr().err
    assert not (tmp_path / "acme-extension").exists()
