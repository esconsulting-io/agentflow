"""The coverage report credits only lines that ran during a test, and names every changed file."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
PRODUCT = {
    # 1: constant, 5: runs at import and in a test, 9: runs only at import, 13: never runs, 17: runs only in a test.
    "product/imported.py": """\
LIMIT = 3


def shared():
    return LIMIT


def at_import():
    return shared()


def unused():
    return None


def in_test():
    return LIMIT


at_import()
""",
    # Loaded by path, like PROMPT.py and ARTIFACT.py files.
    "product/BLOCK.py": "def block():\n    return 'block'\n",
    "product/unloaded.py": "VALUE = 1\n",
    "product/unchanged.py": "def unchanged():\n    return 1\n",
    "outside.py": "def outside():\n    return 1\n",
}
TESTS = """\
import importlib.util

from outside import outside
from product import imported
from product.unchanged import unchanged

spec = importlib.util.spec_from_file_location("block", "product/BLOCK.py")
block = importlib.util.module_from_spec(spec)
spec.loader.exec_module(block)


def test_first():
    assert imported.in_test() == 3
    assert outside() == unchanged() == 1


def test_second():
    assert imported.shared() == 3
    assert block.block() == "block"
"""


def git(root: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *arguments], cwd=root, check=True, capture_output=True)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A repository whose last commit adds every product file except ``product/unchanged.py``."""
    for name, text in {
        **PRODUCT,
        "test_product.py": TESTS,
        "pyproject.toml": '[tool.coverage.run]\nsource = ["product"]\nrelative_files = true\n',
    }.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "pyproject.toml", "test_product.py", "product/unchanged.py")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "change")
    return tmp_path


def measure(project: Path, *arguments: str) -> tuple[str, dict[str, dict[int, int]]]:
    """Run the project's tests and build the report as CI does; return the job output and the hits per file."""
    environment = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": f"{ROOT}{os.pathsep}{project}",
        "COVERAGE_FILE": "reports/.coverage",
    }
    (project / "reports").mkdir(exist_ok=True)
    for command in (
        ["-m", "pytest", "-q", "-p", "scripts.changed_coverage_plugin", "-p", "no:cacheprovider", *arguments],
        ["-m", "coverage", "combine", "--keep", "--data-file=.coverage", "reports/.coverage"],
        ["-I", str(ROOT / "scripts/changed_coverage.py"), ".coverage", "lcov.info"],
    ):
        environment = environment if "pytest" in command else {"PATH": os.environ["PATH"]}
        run = subprocess.run([sys.executable, *command], cwd=project, env=environment, capture_output=True, text=True)
        assert run.returncode == 0, run.stdout + run.stderr
    hits: dict[str, dict[int, int]] = {}
    for line in (project / "lcov.info").read_text().splitlines():
        key, _, value = line.partition(":")
        if key == "SF":
            file = hits[value] = {}
        elif key == "DA":
            number, count = value.split(",")[:2]
            file[int(number)] = int(count)
    return run.stdout, hits


@pytest.mark.parametrize("workers", ["0", "2"])
def test_only_lines_that_ran_during_a_test_are_covered(project, workers):
    output, hits = measure(project, "-n", workers)

    covered = {name: sorted(line for line, count in lines.items() if count) for name, lines in hits.items()}
    # ``LIMIT = 3`` and ``at_import`` ran only while the module was imported. ``shared`` ran then and in a test.
    assert covered == {"product/imported.py": [5, 17], "product/BLOCK.py": [2], "product/unloaded.py": []}
    # Bugspray ignores a line or file that the report leaves out, so each must be listed as not covered.
    assert {1, 9, 13} <= hits["product/imported.py"].keys()
    assert hits["product/unloaded.py"] == {1: 0}
    assert output.count("::warning") == 1
    assert "::warning file=product/unloaded.py::" in output


def test_change_that_no_test_loads_is_reported_as_not_covered(project):
    (project / "product/other.py").write_text("OTHER = 1\n")
    git(project, "add", "product/other.py")
    git(project, "commit", "-qm", "other")

    output, hits = measure(project, "-n", "0")

    assert hits == {"product/other.py": {1: 0}}
    assert "::warning file=product/other.py::" in output


def test_change_without_a_measured_file_gives_a_valid_empty_report(project):
    (project / "notes.md").write_text("notes")
    git(project, "add", "notes.md")
    git(project, "commit", "-qm", "docs")

    output, hits = measure(project, "-n", "0")

    assert (output, hits) == ("", {})
    assert (project / "lcov.info").read_text() == "TN:\n"
