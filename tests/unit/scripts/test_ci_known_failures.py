from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from scripts import ci_known_failures as module

_ROOT = Path(__file__).resolve().parents[3]


def test_parse_entries_skips_comments_and_blanks() -> None:
    assert module.parse_entries("# header\n\ntests/a.py::t\n  tests/b.py::t[x y]  \n") == [
        "tests/a.py::t",
        "tests/b.py::t[x y]",
    ]


def test_format_errors_flags_duplicates_order_and_foreign_ids() -> None:
    assert module.format_errors(["tests/a.py::t", "tests/b.py::t"]) == []
    errors = module.format_errors(["tests/b.py::t", "tests/a.py::t", "tests/a.py::t", "other::t"])
    assert "duplicate entry: tests/a.py::t" in errors
    assert any("sorted" in error for error in errors)
    assert "not a tests/ node ID: other::t" in errors


def test_added_entries_is_the_growth_only() -> None:
    assert module.added_entries(["tests/a.py::t"], ["tests/a.py::t", "tests/b.py::t"]) == []
    assert module.added_entries(["tests/a.py::t", "tests/c.py::t"], ["tests/a.py::t"]) == ["tests/c.py::t"]


def test_the_checked_in_list_is_well_formed() -> None:
    entries = module.parse_entries((_ROOT / module.DEFAULT_LIST).read_text(encoding="utf-8"))
    assert entries
    assert module.format_errors(entries) == []


def _run(tmp_path: Path, listed: list[str]) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_sample.py").write_text(
        "def test_fails():\n    assert False\n\n\ndef test_passes():\n    assert True\n", encoding="utf-8"
    )
    known = tmp_path / "known.txt"
    known.write_text("".join(f"{entry}\n" for entry in listed), encoding="utf-8")
    environment = {
        **os.environ,
        "CI_KNOWN_FAILURES_FILE": str(known),
        "CI_REPORT_DIR": str(tmp_path / "reports"),
        "PYTHONPATH": str(_ROOT),
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "scripts.ci_known_failures", "-p", "no:cacheprovider", "-q",
         "--noconftest", "--no-cov", "-o", "addopts=", "test_sample.py"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )  # fmt: skip


def test_a_listed_failure_does_not_block_and_an_unlisted_one_does(tmp_path: Path) -> None:
    listed = _run(tmp_path, ["test_sample.py::test_fails"])
    assert listed.returncode == 0, listed.stdout
    assert "1 xfailed" in listed.stdout

    unlisted = _run(tmp_path, [])
    assert unlisted.returncode == 1, unlisted.stdout


def test_a_listed_test_that_passes_is_reported_for_removal(tmp_path: Path) -> None:
    result = _run(tmp_path, ["test_sample.py::test_fails", "test_sample.py::test_passes"])
    assert result.returncode == 0, result.stdout
    assert "::warning file=verification/context_routing_known_failures.txt::test_sample.py::test_passes" in (
        result.stdout
    )
    report = tmp_path / "reports" / "known-failures-now-passing.txt"
    assert report.read_text(encoding="utf-8") == "test_sample.py::test_passes\n"
