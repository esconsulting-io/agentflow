"""Record which lines of a pull request's changed files run while tests run.

Loaded with ``-p scripts.changed_coverage_plugin`` in the hosted test jobs and in preflight. SlipCover puts a probe
into the bytecode of each line of the changed files, and nothing else slows down. It does not trace frames, so greenlet
switches inside SQLAlchemy cannot credit a line to the wrong file.

A line counts only if it ran after the first test of its process started. What ran while modules were imported and
tests were collected proves nothing about a test, so it stays uncovered until a test runs it again.

The result is an ordinary coverage.py data file at ``COVERAGE_FILE``. ``scripts/changed_coverage.py`` reads it.
"""

from __future__ import annotations

import os
from pathlib import Path

from coverage import CoverageData
import pytest
from slipcover import ImportManager, Slipcover
from slipcover.importer import wrap_spec_from_file_location

from scripts.changed_coverage import changed_files

# SlipCover's probe treats a threshold below -1 as "record every hit and never remove the probe". The default removes a
# probe after its first hits, so a function that already ran during an import would look unused by the tests.
_KEEP_PROBES = -2
_WORKER_OUTPUT = "changed_coverage"


class ChangedFiles:
    """SlipCover file matcher for an exact set of files."""

    def __init__(self, root: Path, names: list[str]) -> None:
        self._paths = {str(root / name) for name in names}

    def matches(self, filename: str | Path | None) -> bool:
        return filename is not None and os.path.abspath(filename) in self._paths


class ChangedCoverage:
    """Measures this process; under pytest-xdist the controller collects what every worker measured."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._executed: dict[str, set[int]] = {}
        self._testing = False
        self._slipcover = Slipcover(d_miss_threshold=_KEEP_PROBES)
        if names := changed_files(root):
            matcher = ChangedFiles(root, names)
            ImportManager(self._slipcover, matcher).__enter__()
            # Prompt blocks, artifacts and context files are loaded by path, which bypasses the import system.
            wrap_spec_from_file_location(self._slipcover, matcher)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self) -> None:
        if not self._testing:
            self._testing = True
            # Forgets every line seen so far and keeps the probes.
            self._slipcover.signal_child_process()

    def _add(self, executed: dict[str, list[int]]) -> None:
        for name, lines in executed.items():
            self._executed.setdefault(name, set()).update(lines)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node) -> None:
        # A crashed worker has no output; pytest-xdist already fails the run for it.
        self._add(getattr(node, "workeroutput", {}).get(_WORKER_OUTPUT, {}))

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self._testing:
            files = self._slipcover.get_coverage()["files"]
            self._add(
                {
                    Path(os.path.abspath(name)).relative_to(self._root).as_posix(): file["executed_lines"]
                    for name, file in files.items()
                }
            )
        if hasattr(session.config, "workeroutput"):
            session.config.workeroutput[_WORKER_OUTPUT] = {
                name: sorted(lines) for name, lines in self._executed.items()
            }
            return
        path = Path(os.environ["COVERAGE_FILE"]).resolve()
        path.unlink(missing_ok=True)
        data = CoverageData(basename=str(path))
        # Includes files without an executed line: the combining job must know that they were measured.
        data.add_lines(self._executed)
        data.close()


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    # Runs before tests/conftest.py imports the product.
    early_config.pluginmanager.register(ChangedCoverage(early_config.rootpath), "changed-coverage")
