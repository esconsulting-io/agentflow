"""Line coverage of the files a pull request changes.

Bugspray's merge risk check and the diff report read only changed lines, so only changed files are measured.
``scripts/changed_coverage_plugin.py`` records them in each test job; this script turns the combined data into
``lcov.info``. It runs in an interpreter that has ``coverage`` but not the project's dependencies.

A wrong report must ask for more review, never less. A changed file that no test loaded is therefore named in the job
output and reported with every line uncovered: Bugspray would ignore a file that the report leaves out.
"""

import argparse
from fnmatch import fnmatch
from pathlib import Path
import subprocess
import tomllib

from coverage import Coverage


def changed_files(root: Path) -> list[str]:
    """The Python files under ``[tool.coverage.run] source`` that differ between the merge commit and its base."""
    settings = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["coverage"]["run"]
    command = ["git", "diff", "--name-only", "-z", "--diff-filter=d", "HEAD^1", "HEAD", "--", *settings["source"]]
    names = subprocess.run(command, cwd=root, check=True, stdout=subprocess.PIPE, text=True).stdout.split("\0")
    return [
        name
        for name in names
        if name.endswith(".py") and not any(fnmatch(name, pattern) for pattern in settings.get("omit", []))
    ]


def write_lcov(root: Path, data_file: Path, lcov: Path) -> list[str]:
    """Write ``lcov`` for every changed file and return the ones no test job could measure."""
    changed = changed_files(root)
    if not changed:
        # A valid report that names no file. Coverage refuses to write one.
        lcov.write_text("TN:\n")
        return []
    coverage = Coverage(data_file=str(data_file))
    coverage.load()
    # Naming the files lists them all, measured or not.
    coverage.lcov_report(morfs=changed, outfile=str(lcov), ignore_errors=True)
    return sorted(set(changed) - coverage.get_data().measured_files())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_file", type=Path)
    parser.add_argument("lcov", type=Path)
    arguments = parser.parse_args()
    for name in write_lcov(Path.cwd(), arguments.data_file, arguments.lcov):
        print(f"::warning file={name}::No test loaded {name}, so all its lines count as not covered.")


if __name__ == "__main__":
    main()
