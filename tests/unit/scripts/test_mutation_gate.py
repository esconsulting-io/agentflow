from __future__ import annotations

from subprocess import CompletedProcess

import pytest

from scripts import mutation_gate


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (0, "3 passed in 0.10s", mutation_gate.SuiteOutcome.GREEN),
        (1, "1 failed, 2 passed in 0.10s", mutation_gate.SuiteOutcome.CAUGHT),
        (0, "3 skipped in 0.10s", mutation_gate.SuiteOutcome.INVALID),
        (2, "1 error in 0.10s", mutation_gate.SuiteOutcome.INVALID),
    ],
)
def test_run_suite_distinguishes_caught_mutations_from_invalid_runs(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    expected: mutation_gate.SuiteOutcome,
) -> None:
    monkeypatch.setattr(
        mutation_gate.subprocess,
        "run",
        lambda *args, **_kwargs: CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=""),
    )

    outcome, _summary = mutation_gate._run_suite(("tests/unit/example.py",), database=False)

    assert outcome is expected
