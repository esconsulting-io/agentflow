import io
import json
from pathlib import Path
import textwrap

import pytest

from scripts import check_ratchet


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(check_ratchet, "_ROOT", tmp_path)
    monkeypatch.setattr(check_ratchet, "BASELINE_PATH", tmp_path / "verification" / "ratchet_baseline.json")
    monkeypatch.setattr(check_ratchet, "_changed_lines", dict)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    (tmp_path / "verification").mkdir()
    return tmp_path


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


def _rules(*ids: str) -> list[check_ratchet.Rule]:
    return [check_ratchet.RULES[rule_id] for rule_id in ids]


def test_env_access_is_counted_outside_config_only() -> None:
    source = textwrap.dedent(
        """
        import os
        from os import getenv as read_env

        A = os.getenv("A")
        B = os.environ["B"]
        C = "C" in os.environ
        D = read_env("D")
        """
    )
    rules = _rules("CFG-1/env-access")

    assert len(check_ratchet.ast_violations("framework/x.py", source, rules)) == 4
    assert check_ratchet.ast_violations("config/settings.py", source, rules) == []
    assert check_ratchet.ast_violations("framework/tenant_discovery.py", source, rules) == []


def test_unowned_tasks_and_http_exceptions_are_counted() -> None:
    source = textwrap.dedent(
        """
        import asyncio
        from fastapi import HTTPException

        async def run(tg: asyncio.TaskGroup) -> None:
            asyncio.create_task(work())
            asyncio.get_running_loop().create_task(work())
            tg.create_task(work())
            raise HTTPException(status_code=404, detail="missing")
        """
    )
    violations = check_ratchet.ast_violations("app/x.py", source, _rules("ASYNC-3/create-task", "ERR-1/HTTPException"))

    assert sorted((v.rule, v.line) for v in violations) == [
        ("ASYNC-3/create-task", 6),
        ("ASYNC-3/create-task", 7),
        ("ERR-1/HTTPException", 9),
    ]


def test_function_length_and_module_size_limits() -> None:
    body = "\n".join(f"    x{i} = {i}" for i in range(check_ratchet.MAX_FUNCTION_LINES))
    long_function = f"def long():\n{body}\n"
    short_function = "def short():\n    return 1\n"
    rules = _rules("ORG-1/function-length", "ORG-1/module-size")

    violations = check_ratchet.ast_violations("framework/x.py", long_function + short_function, rules)
    assert [(v.rule, v.message) for v in violations] == [
        ("ORG-1/function-length", f"long() is {check_ratchet.MAX_FUNCTION_LINES + 1} lines")
    ]

    big = "x = 1\n" * (check_ratchet.MAX_MODULE_LINES + 5)
    [violation] = check_ratchet.ast_violations("framework/big.py", big, rules)
    assert violation.rule == "ORG-1/module-size"
    assert check_ratchet.measure([violation]) == {"ORG-1/module-size": {"framework/big.py": 2005}}
    assert check_ratchet.ast_violations("framework/database/migration_models.py", big, rules) == []


def test_only_production_paths_are_in_scope() -> None:
    assert check_ratchet._in_scope("framework/services/x.py")
    assert check_ratchet._in_scope("main.py")
    assert not check_ratchet._in_scope("tests/unit/test_x.py")
    assert not check_ratchet._in_scope("framework/tests/x.py")
    assert not check_ratchet._in_scope("migrations/versions/0001_x.py")
    assert not check_ratchet._in_scope("scripts/check_ratchet.py")


def test_ratchet_allows_shrinking_and_rejects_growth(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    assert check_ratchet.main(["--regenerate"]) == 0
    assert check_ratchet.load_baseline()["CFG-1/env-access"] == {"framework/a.py": 2}

    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\n")
    assert check_ratchet.main([]) == 0
    assert "1 baseline entries can shrink" in capsys.readouterr().out

    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\nC = os.getenv('C')\n")
    assert check_ratchet.main([]) == 1
    out = capsys.readouterr().out
    assert "[CFG-1/env-access] framework/a.py: 3 violation(s), baseline allows 2" in out
    assert "framework/a.py:4: os.getenv" in out
    assert "Good example: config/tenant_database.py:38" in out

    _write(repo, "framework/new.py", "import os\nA = os.getenv('A')\n")
    assert check_ratchet.main(["--paths", "framework/new.py"]) == 1


def test_update_lowers_and_never_raises(repo: Path) -> None:
    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    _write(repo, "framework/b.py", "import os\nA = os.getenv('A')\n")
    assert check_ratchet.main(["--regenerate"]) == 0

    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\n")
    _write(repo, "framework/b.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    _write(repo, "framework/c.py", "import os\nA = os.getenv('A')\n")
    assert check_ratchet.main(["--update"]) == 1

    assert check_ratchet.load_baseline()["CFG-1/env-access"] == {"framework/a.py": 1, "framework/b.py": 1}


def test_ruff_rules_are_ratcheted(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(
        repo,
        "framework/q.py",
        """
        def query(cursor, table):
            cursor.execute(f"SELECT * FROM {table}")

        def lazy():
            import json
            return json
        """,
    )
    current = check_ratchet.measure(check_ratchet.collect(["framework/q.py"], _rules("QRY-5/S608", "LAYER-1/PLC0415")))
    assert current == {"QRY-5/S608": {"framework/q.py": 1}, "LAYER-1/PLC0415": {"framework/q.py": 1}}

    assert check_ratchet.main(["--paths", "framework/q.py", "--rule", "QRY-5/S608"]) == 1
    assert "[QRY-5/S608] framework/q.py" in capsys.readouterr().out


def test_hook_mode_reports_to_claude_with_exit_2(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check_ratchet.write_baseline({})
    _write(repo, "app/x.py", "from fastapi import HTTPException\n\ndef f():\n    raise HTTPException(400)\n")
    payload = {"tool_name": "Edit", "tool_input": {"file_path": str(repo / "app" / "x.py")}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    assert check_ratchet.main(["--hook"]) == 2
    assert "[ERR-1/HTTPException] app/x.py" in capsys.readouterr().err

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"file_path": str(repo / "README.md")}})))
    assert check_ratchet.main(["--hook"]) == 0


def test_checked_in_baseline_names_every_rule() -> None:
    baseline = json.loads(check_ratchet.BASELINE_PATH.read_text(encoding="utf-8"))
    assert set(baseline["rules"]) == set(check_ratchet.RULES)
    assert baseline["limits"] == {
        "max_complexity": check_ratchet.MAX_COMPLEXITY,
        "max_function_lines": check_ratchet.MAX_FUNCTION_LINES,
        "max_module_lines": check_ratchet.MAX_MODULE_LINES,
    }
