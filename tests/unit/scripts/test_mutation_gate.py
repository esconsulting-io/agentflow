from __future__ import annotations

import ast
from contextlib import nullcontext
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import mutation_gate


@pytest.mark.parametrize(
    ("source", "old", "new", "expected"),
    [
        (
            "async def read():\n    yield await shield(task)\n",
            "yield await shield(task)",
            "yield await task",
            "async def read():\n    yield await task\n",
        ),
        ("call(value=1, session=session)\n", "session=session,", "", "call(value=1)\n"),
        (
            '@tool(concurrency="coordination")\ndef ask():\n    pass\n',
            'concurrency="coordination",',
            "",
            "@tool()\ndef ask():\n    pass\n",
        ),
        (
            'query = "SELECT * FROM rows WHERE owner IS NOT NULL"\n',
            "WHERE owner IS NOT NULL",
            "",
            'query = "SELECT * FROM rows "\n',
        ),
    ],
)
def test_mutations_cross_formatting_without_losing_unique_target(source, old, new, expected):
    mutation = mutation_gate.Mutation("formatting", "example.py", old, new, "behavior", ())
    for candidate in (source, ast.unparse(ast.parse(source))):
        changed = mutation_gate.mutated_source(mutation, candidate.encode())
        assert changed is not None
        assert ast.dump(ast.parse(changed)) == ast.dump(ast.parse(expected))
        assert mutation_gate.mutated_source(mutation, (candidate + "\n" + candidate).encode()) is None


def test_mutation_tokens_preserve_literal_whitespace_and_unicode_columns():
    mutation = mutation_gate.Mutation("quoted", "example.py", "WHERE label = 'a b'", "WHERE TRUE", "behavior", ())
    assert mutation_gate.mutated_source(mutation, b"q = \"SELECT * WHERE label = 'a b'\"") is not None
    assert mutation_gate.mutated_source(mutation, b"q = \"SELECT * WHERE label = 'a  b'\"") is None
    multiline = mutation_gate.Mutation("multiline", "example.py", '"""first\n value"""', '"changed"', "behavior", ())
    assert mutation_gate.mutated_source(multiline, b'q = """first\n value"""') is not None
    assert mutation_gate.mutated_source(multiline, b'q = """first\nvalue"""') is None
    unsupported = mutation_gate.Mutation(
        "foreign", "example.py", "WHERE label = 'first\n value'", "WHERE TRUE", "behavior", ()
    )
    assert mutation_gate.mutated_source(unsupported, ("q = " + repr(unsupported.old)).encode()) is None
    source = 'async def read():\n    label = "é"; yield (await shield(task))\n'
    for function in (None, "read"):
        mutation = mutation_gate.Mutation(
            "unicode", "example.py", "await shield(task)", "await task", "behavior", (), function=function
        )
        changed = mutation_gate.mutated_source(mutation, source.encode())
        assert changed == source.replace("await shield(task)", "await task").encode()


@pytest.mark.parametrize(
    ("body", "teardown", "expected"),
    [
        ("pass", "pass", mutation_gate.SuiteOutcome.GREEN),
        ("assert False", "pass", mutation_gate.SuiteOutcome.CAUGHT),
        ("pytest.skip('missing prerequisite')", "pass", mutation_gate.SuiteOutcome.INVALID),
        ("raise ConnectionError('service down')", "pass", mutation_gate.SuiteOutcome.INVALID),
        ("assert False", "raise RuntimeError('cleanup failed')", mutation_gate.SuiteOutcome.INVALID),
    ],
    ids=["survivor", "caught", "skip", "connection", "teardown-after-failure"],
)
def test_only_observed_test_failures_kill_mutants(tmp_path, body, teardown, expected):
    test = tmp_path / "test_example.py"
    test.write_text(f"""import pytest
@pytest.fixture
def resource():
    yield
    {teardown}
def test_example(resource):
    {body}
""")
    outcome, _ = mutation_gate._run_suite(
        (test.name,), root=tmp_path, env={"PYTHONPATH": str(Path.cwd()), "CI_FAIL_ON_SKIP": "1"}, label="example"
    )
    assert outcome == expected


def test_setup_failure_and_red_baseline_abort_before_mutation(tmp_path):
    test = tmp_path / "test_example.py"
    test.write_text("import pytest\n@pytest.fixture\ndef resource(): assert False\ndef test_example(resource): pass\n")
    outcome, _ = mutation_gate._run_suite(
        (test.name,), root=tmp_path, env={"PYTHONPATH": str(Path.cwd())}, label="setup"
    )
    assert outcome is mutation_gate.SuiteOutcome.INVALID
    test.write_text("def test_example(): assert False\n")
    mutation = mutation_gate.Mutation("red", "absent.py", "True", "False", "broken", (test.name,))
    for name in ("mutation_probe", "ci_test_sharding"):
        path = Path(f"scripts/{name}.py")
        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / path).write_bytes(path.read_bytes())
    with pytest.raises(RuntimeError, match="red baseline"):
        list(mutation_gate._lane(tmp_path, {1: [mutation]}, False))


def test_timeout_aborts_instead_of_reporting_a_kill(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired):
        mutation_gate._execute([sys.executable, "-c", "import time; time.sleep(60)"], tmp_path, {}, timeout=0.05)


def test_a_crashed_suite_reports_the_fatal_error_and_the_crashing_thread() -> None:
    crash = "\n".join(
        [
            "........",
            "Fatal Python error: Segmentation fault",
            "",
            "Current thread 0x00007f (most recent call first):",
            '  File "/app/framework/example.py", line 42 in crash_here',
            *[f'  File "/venv/site-packages/pkg/mod{index}.py", line 1 in frame' for index in range(80)],
            '  File "/app/tests/integration/test_example.py", line 7 in test_crashing',
            "",
            "Thread 0x00007e (most recent call first):",
            '  File "/venv/threading.py", line 1 in idle_worker',
            "",
            "Extension modules: _brotli, psutil (total: 2)",
        ]
    )
    outcome, summary = mutation_gate._classify(-11, crash, None)
    assert outcome is mutation_gate.SuiteOutcome.INVALID
    assert "exit -11" in summary
    assert "Fatal Python error: Segmentation fault" in summary
    assert 'File "/app/framework/example.py", line 42 in crash_here' in summary
    assert "line 7 in test_crashing" in summary
    assert "idle_worker" not in summary
    assert "Extension modules" not in summary


def test_history_clock_mutation_tracks_its_function_across_formatting():
    mutation = next(entry for entry in mutation_gate.MUTATIONS if entry.id == "M24-sent-at-anchor-wall-clock")
    expression = b"started_at.replace(\n        microsecond = 0,\n    )"
    source = (
        b"def other(started_at):\n    return started_at.replace(microsecond=0)\n\n"
        b"def stamp_user_message(started_at):\n    return " + expression + b"\n"
    )
    assert mutation_gate.mutated_source(mutation, source) == source.replace(expression, mutation.new.encode())
    assert mutation_gate.mutated_source(mutation, source + b"    return " + expression + b"\n") is None


def test_capacity_mutation_selects_its_qualified_method_and_rejects_ambiguity():
    mutation = next(entry for entry in mutation_gate.MUTATIONS if entry.id == "M123-tool-root-capacity-bypass")
    expression = b"self.counts.get(\n            lease.scope, 0,\n        ) < settings.TOOL_ROOT_CONCURRENCY_LIMIT"
    source = (
        b"class OtherPool:\n    def acquire(self, lease):\n        return "
        + mutation.old.encode()
        + b"\n\nclass _LocalPool:\n    def acquire(self, lease):\n        return "
        + expression
        + b"\n"
    )
    assert mutation_gate.mutated_source(mutation, source) == source.replace(expression, b"True")
    assert mutation_gate.mutated_source(mutation, source + b"        return " + expression + b"\n") is None
    assert mutation_gate.mutated_source(mutation, source.replace(b"class _LocalPool:", b"class RenamedPool:")) is None


def test_guarded_paths_cover_every_mutation_and_exist():
    # CI skips the gate on pull requests whose diff touches none of these files.
    paths = mutation_gate.guarded_paths()
    assert "scripts/mutation_gate.py" in paths
    for mutation in mutation_gate.MUTATIONS:
        assert mutation.path in paths
        assert {test.split("::", 1)[0] for test in mutation.tests} <= set(paths)
    assert [path for path in paths if not Path(path).exists()] == []


def test_every_mutation_still_targets_exactly_one_expression_in_its_source():
    # A refactor that rewrites a mutation's target (renamed or hoisted imports) leaves the mutant unapplied,
    # and the gate then reports it as surviving on every pull request that runs the shard.
    unmatched = [
        mutation.id
        for mutation in mutation_gate.MUTATIONS
        if mutation_gate.mutated_source(mutation, Path(mutation.path).read_bytes()) is None
    ]
    assert unmatched == []


def test_changed_tests_follow_catalog_reads_even_when_the_source_was_removed(tmp_path):
    from scripts.changed_tests import related_tests

    gate = tmp_path / "scripts/mutation_gate.py"
    gate.parent.mkdir()
    gate.touch()
    check = "tests/unit/scripts/test_mutation_gate.py"
    (tmp_path / check).parent.mkdir(parents=True)
    (tmp_path / check).write_text("from scripts import mutation_gate\n")
    assert related_tests(["framework/unrelated.py"], tmp_path) == []
    assert related_tests(["framework/workers/outbox_handlers.py"], tmp_path) == [check]


@pytest.mark.parametrize("copies", [0, 2])
def test_history_gate_reports_missing_or_duplicate_invalidation(copies, tmp_path, monkeypatch, capsys):
    mutation = next(entry for entry in mutation_gate.MUTATIONS if entry.id == "M11-history-delete-invalidation")
    path = tmp_path / mutation.path
    path.parent.mkdir(parents=True)
    call = "    await history_rebuilder.invalidate_history_caches(conversation_id)\n"
    path.write_text("async def cleanup(conversation_id):\n    pass\n" + call * copies)
    monkeypatch.setattr(mutation_gate, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["mutation_gate.py", "--id", mutation.id])
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    monkeypatch.setattr(mutation_gate, "_template", lambda _root, env: nullcontext(env))
    monkeypatch.setattr(
        mutation_gate, "_run_suite", lambda *_args, **_kwargs: (mutation_gate.SuiteOutcome.GREEN, "passed")
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/unused")
    with pytest.raises(SystemExit) as failure:
        mutation_gate.main()
    assert failure.value.code == 1
    assert f"{mutation.id}: STALE — expected exactly one mutation target in {mutation.path}" in capsys.readouterr().out


def test_survivor_fails_gate_without_exposing_mutation_to_reader(tmp_path, monkeypatch, capsys):
    source = tmp_path / "target.py"
    source.write_text("flag = True\n")
    (tmp_path / "scripts").mkdir()
    for name in ("mutation_probe", "ci_test_sharding"):
        path = Path(f"scripts/{name}.py")
        (tmp_path / path).write_bytes(path.read_bytes())
    (tmp_path / "test_target.py").write_text(f"""from pathlib import Path
from target import flag

def test_reader():
    assert Path({str(source)!r}).read_text() == "flag = True\\n"
    if not flag:
        Path({str(tmp_path / "observed")!r}).touch()
""")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    mutation = mutation_gate.Mutation("survivor", "target.py", "True", "False", "ignored", ("test_target.py",))
    monkeypatch.setattr(mutation_gate, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mutation_gate, "MUTATIONS", (mutation,))
    monkeypatch.setattr(sys, "argv", ["mutation_gate.py"])
    with pytest.raises(SystemExit) as failure:
        mutation_gate.main()
    assert failure.value.code == 1
    assert (tmp_path / "observed").exists()
    assert "SURVIVED survivor" in capsys.readouterr().out
