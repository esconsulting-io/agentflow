from __future__ import annotations

import ast
from contextlib import nullcontext, suppress
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace

import pytest

from scripts import mutation_gate

# What a source tree needs for the gate to run suites from it.
_GATE_SCRIPTS = ("mutation_probe", "ci_test_sharding", "mutation_forkserver", "cold_import_worker")


@pytest.fixture(autouse=True)
def _private_cancellation(monkeypatch):
    # A failed or interrupted run cancels every other suite of that run through this event.
    monkeypatch.setattr(mutation_gate, "_CANCELLED", Event())


@pytest.fixture
def fork_server(tmp_path):
    with mutation_gate._fork_server(Path.cwd(), {}, tmp_path / "forkserver") as server:
        yield server


def _gate_tree(root: Path) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    for name in _GATE_SCRIPTS:
        path = Path(f"scripts/{name}.py")
        (root / path).write_bytes(path.read_bytes())


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        # A killed grandchild is reparented and reaped asynchronously.
        # It can vanish between the two checks, and macOS has no /proc: the next round's kill then decides.
        with suppress(FileNotFoundError, ProcessLookupError):
            if Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
                return True
        time.sleep(0.05)
    return False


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
def test_only_observed_test_failures_kill_mutants(tmp_path, fork_server, body, teardown, expected):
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
        (test.name,),
        root=tmp_path,
        env={"PYTHONPATH": str(Path.cwd()), "CI_FAIL_ON_SKIP": "1"},
        label="example",
        server=fork_server,
    )
    assert outcome == expected


def test_setup_failure_and_red_baseline_abort_before_mutation(tmp_path, fork_server):
    source = tmp_path / "source"
    _gate_tree(source)
    test = source / "test_example.py"
    test.write_text("import pytest\n@pytest.fixture\ndef resource(): assert False\ndef test_example(resource): pass\n")
    outcome, _ = mutation_gate._run_suite(
        (test.name,), root=source, env={"PYTHONPATH": str(Path.cwd())}, label="setup", server=fork_server
    )
    assert outcome is mutation_gate.SuiteOutcome.INVALID
    test.write_text("def test_example(): assert False\n")
    # Applying this mutation would fail on the missing file, so the gate must stop at the red baseline first.
    mutation = mutation_gate.Mutation("red", "absent.py", "True", "False", "broken", (test.name,))
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(RuntimeError, match="red baseline"):
        mutation_gate._run_groups(
            [mutation_gate._Group(1, False, [mutation])],
            source=source,
            directory=work,
            env={"PYTHONPYCACHEPREFIX": str(work / "cache")},
            workers=2,
        )


def test_suites_leave_no_process_behind_on_exit_or_timeout(tmp_path, fork_server):
    pid = tmp_path / "pid"
    leaves = f"import subprocess; open({str(pid)!r}, 'w').write(str(subprocess.Popen(['sleep', '60']).pid))"
    assert fork_server.execute([sys.executable, "-c", leaves], tmp_path, {})[0] == 0
    assert _gone(int(pid.read_text()))
    hangs = f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    with pytest.raises(subprocess.TimeoutExpired):
        fork_server.execute([sys.executable, "-c", hangs], tmp_path, {}, timeout=2)
    assert _gone(int(pid.read_text()))


def test_interruption_kills_every_suite_process_and_leaves_sources_unmutated(tmp_path):
    source = tmp_path / "source"
    _gate_tree(source)
    (source / "target.py").write_text("flag = True\n")
    pids = tmp_path / "pids"
    (source / "test_target.py").write_text(f"""import os, subprocess, time
from pathlib import Path
from target import flag

def test_target():
    if not flag:
        child = subprocess.Popen(["sleep", "60"])
        Path({str(pids)!r}).write_text(f"{{os.getpid()}} {{child.pid}}")
        time.sleep(60)
""")
    mutation = mutation_gate.Mutation("hangs", "target.py", "True", "False", "hangs", ("test_target.py",))
    work = tmp_path / "work"
    work.mkdir()

    interrupted = []

    def interrupt_once_running():
        while not pids.exists():
            time.sleep(0.05)
        interrupted.append(time.monotonic())
        mutation_gate._CANCELLED.set()

    Thread(target=interrupt_once_running, daemon=True).start()
    with pytest.raises(InterruptedError):
        mutation_gate._run_groups(
            [mutation_gate._Group(1, False, [mutation])],
            source=source,
            directory=work,
            env={"PYTHONPYCACHEPREFIX": str(work / "cache")},
            workers=1,
        )
    # The suite would sleep for a minute; interruption kills it instead of waiting.
    assert time.monotonic() - interrupted[0] < 30
    suite, grandchild = map(int, pids.read_text().split())
    assert _gone(suite)
    assert _gone(grandchild)
    assert (source / "target.py").read_text() == "flag = True\n"
    assert (work / "worker-1" / "target.py").read_text() == "flag = True\n"


def test_forked_suites_start_with_third_party_modules_and_no_first_party_module(tmp_path):
    root = tmp_path / "source"
    _gate_tree(root)
    package = root / "firstparty"
    package.mkdir()
    # Stands in for a third-party package that only first-party code imports.
    (package / "__init__.py").write_text("import email.mime.text\nVALUE = 1\n")
    (root / "conftest.py").write_text("import os\nos.environ['GATE_CONFTEST'] = 'set'\n")
    (root / "test_probe.py").write_text("import firstparty\n\ndef test_probe():\n    pass\n")
    env = {"PYTHONPATH": str(root)}
    show = [
        sys.executable,
        "-c",
        "import json, sys, firstparty; print(json.dumps([sorted(sys.modules), firstparty.VALUE]))",
    ]
    with mutation_gate._fork_server(root, {}, tmp_path / "forkserver") as server:
        with pytest.raises(RuntimeError, match="PYTHONHASHSEED differs"):
            server.execute(show, root, {**env, "PYTHONHASHSEED": "1"})
        assert server.preload(root, env, ("-p", "no:cacheprovider", "test_probe.py")) == {"GATE_CONFTEST": "set"}
        code, output = server.execute(
            [sys.executable, "-c", "import json, sys; print(json.dumps(sorted(sys.modules)))"], root, env
        )
        assert code == 0
        preloaded = json.loads(output.splitlines()[-1])
        assert "email.mime.text" in preloaded
        assert not {"firstparty", "test_probe", "conftest"} & set(preloaded)
        # Every child imports first-party sources afresh, so an edit between two suites is always seen.
        for value in (1, 22):  # sizes differ: bytecode is keyed on whole-second mtime and size
            (package / "__init__.py").write_text(f"import email.mime.text\nVALUE = {value}\n")
            code, output = server.execute(show, root, env)
            assert (code, json.loads(output.splitlines()[-1])[1]) == (0, value)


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
    assert related_tests(["agentflow_core/unrelated.py"], tmp_path) == []
    assert related_tests(["agentflow_core/workers/outbox_handlers.py"], tmp_path) == [check]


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
    monkeypatch.setattr(mutation_gate, "_template", lambda _root, env, _server: nullcontext(env))
    server = SimpleNamespace(preload=lambda *_args: {}, close=lambda: None)
    monkeypatch.setattr(mutation_gate, "_fork_server", lambda *_args: nullcontext(server))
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
    _gate_tree(tmp_path)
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
