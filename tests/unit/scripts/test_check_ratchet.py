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
    monkeypatch.setattr(check_ratchet, "branch_files", check_ratchet.BranchFiles)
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
            owned = asyncio.create_task(work())
            await owned
            raise HTTPException(status_code=404, detail="missing")
        """
    )
    violations = check_ratchet.ast_violations("app/x.py", source, _rules("ASYNC-3/create-task", "ERR-1/HTTPException"))

    assert sorted((v.rule, v.line) for v in violations) == [
        ("ASYNC-3/create-task", 6),
        ("ASYNC-3/create-task", 7),
        ("ERR-1/HTTPException", 11),
    ]


def test_noqa_without_rule_reason_counts_as_a_violation_and_reasoned_waivers_are_counted() -> None:
    source = textwrap.dedent(
        """
        q = f"SELECT {cols}"  # noqa: S608
        r = f"SELECT {cols}"  # noqa: S608  # QRY-5: cols come from the fixed COLUMNS tuple
        import heavy  # noqa: PLC0415  # LAYER-1: optional dependency loaded on demand
        import other  # noqa: PLC0415, S608  # LAYER-1: lazy
        def big():  # noqa: C901
            pass
        while not ready():  # noqa: ASYNC110  # ASYNC-1: polls shared Redis state
            pass
        x = 1  # noqa: E501
        """
    )
    ids = {
        rule_id + suffix
        for rule_id in ("QRY-5/S608", "ORG-1/C901", "LAYER-1/PLC0415", "ASYNC-1/ASYNC")
        for suffix in ("", "-waived")
    }

    found = sorted((v.rule, v.line) for v in check_ratchet.waiver_violations("framework/x.py", source, ids))

    assert found == [
        ("ASYNC-1/ASYNC-waived", 8),
        ("LAYER-1/PLC0415-waived", 4),
        ("LAYER-1/PLC0415-waived", 5),
        ("ORG-1/C901", 6),
        ("QRY-5/S608", 2),
        ("QRY-5/S608", 5),
        ("QRY-5/S608-waived", 3),
    ]


def test_single_site_rules_flag_construction_outside_the_owner() -> None:
    source = textwrap.dedent(
        """
        import asyncio
        import sqlalchemy as sa
        from sqlalchemy import Table as T
        from docx.table import Table

        response = StreamingResponse(gen())
        a = sa.Table("a", meta)
        b = T("b", meta)
        c = Table(element, parent)
        frame = {"type": "error", "content": "x"}
        other = {"type": "end"}
        await redis.incr(key)
        pipeline.incr(key).expire(key, 60)
        await redis.eval(SCRIPT, 1, key)
        model.eval()
        client = aioredis.from_url(url)
        pool = BlockingConnectionPool(max_connections=2)
        asyncio.run(main())
        """
    )
    rules = _rules(
        "STRM-1/streaming-response",
        "DATA-6/table",
        "ERR-2/error-frame",
        "CONN-2/redis-incr",
        "CONN-2/redis-eval",
        "CONN-2/redis-client",
        "ASYNC-1/asyncio-run",
    )

    found = sorted((v.rule, v.line) for v in check_ratchet.ast_violations("framework/x.py", source, rules))
    assert found == [
        ("ASYNC-1/asyncio-run", 19),
        ("CONN-2/redis-client", 17),
        ("CONN-2/redis-client", 18),
        ("CONN-2/redis-eval", 15),
        ("CONN-2/redis-incr", 13),
        ("DATA-6/table", 8),
        ("DATA-6/table", 9),
        ("ERR-2/error-frame", 11),
        ("STRM-1/streaming-response", 7),
    ]

    owners = {
        "framework/streaming/response.py": "STRM-1/streaming-response",
        "framework/database/migration_models.py": "DATA-6/table",
        "framework/streaming/event_json.py": "ERR-2/error-frame",
        "framework/budget/escrow.py": "CONN-2/redis-client",
        "framework/database/tenant_provisioning_jobs.py": "ASYNC-1/asyncio-run",
    }
    for owner, rule_id in owners.items():
        assert rule_id not in {v.rule for v in check_ratchet.ast_violations(owner, source, rules)}


def test_http_client_construction_counts_calls_not_annotations() -> None:
    source = textwrap.dedent(
        """
        import aiohttp
        import boto3
        import httpx
        from httpx import AsyncClient as C

        def build(client: httpx.AsyncClient) -> httpx.Client:
            a = httpx.AsyncClient(timeout=5)
            b = httpx.Client()
            c = aiohttp.ClientSession()
            d = boto3.client("s3")
            e = boto3.resource("s3")
            f = C()
            g = session.client("s3")
            return client
        """
    )
    rules = _rules("CONN-3/http-client")

    found = [(v.line, v.message) for v in check_ratchet.ast_violations("framework/x.py", source, rules)]
    assert sorted(found) == [
        (8, "httpx.AsyncClient(...)"),
        (9, "httpx.Client(...)"),
        (10, "aiohttp.ClientSession(...)"),
        (11, "boto3.client(...)"),
        (12, "boto3.resource(...)"),
        (13, "C(...)"),
    ]
    for owner in check_ratchet._HTTP_CLIENT_OWNERS:
        assert check_ratchet.ast_violations(owner, source, rules) == []


def test_logging_rules_count_reraise_missing_event_and_stdlib_loggers() -> None:
    source = textwrap.dedent(
        """
        import logging
        log = logging.getLogger(__name__)

        try:
            work()
        except ValueError:
            logger.error("failed")
            raise
        except KeyError as exc:
            self.logger.exception("failed", event="x.failed")
            cleanup()
            raise
        except OSError as exc:
            logger.error("failed", event="x.failed")
            raise Wrapped() from exc
        except TypeError:
            logger.warning("slow", event="x.slow")
            logger.info("fine")
            logger.debug("fine")
        """
    )
    rules = _rules("OBS-1/log-and-reraise", "OBS-2/warning-event", "OBS-2/stdlib-logger")

    found = sorted((v.rule, v.line) for v in check_ratchet.ast_violations("framework/x.py", source, rules))
    assert found == [
        ("OBS-1/log-and-reraise", 8),
        ("OBS-1/log-and-reraise", 11),
        ("OBS-2/stdlib-logger", 3),
        ("OBS-2/warning-event", 8),
    ]
    owned = check_ratchet.ast_violations("framework/logging/setup.py", source, rules)
    assert "OBS-2/stdlib-logger" not in {v.rule for v in owned}


def test_settings_module_import_counts_only_the_module_form() -> None:
    source = textwrap.dedent(
        """
        from config import settings
        from config import environment as envvars, settings as config_settings
        from config import environment as envvars
        from config.settings import settings
        """
    )
    rules = _rules("CFG-1/settings-module-import")

    found = [v.line for v in check_ratchet.ast_violations("framework/x.py", source, rules)]
    assert found == [2, 3]


def test_broad_catch_rules_count_4xx_and_missing_tracebacks() -> None:
    source = textwrap.dedent(
        """
        try:
            check()
        except Exception as exc:
            raise HTTPException(403, "denied") from exc
        except (ValueError, BaseException):
            raise ApiError(status_code=status.HTTP_401_UNAUTHORIZED, code="x", message="m")
        except Exception as exc:
            raise HTTPException(503, "unavailable") from exc
        except Exception:
            logger.warning("ignored")
        except Exception:
            logger.exception("logged")
        except Exception:
            logger.warning("logged", exc_info=True)
        except Exception:
            logger.warning("no trace", exc_info=False)
        except ValueError:
            pass
        except:
            pass
        """
    )
    rules = _rules("ERR-5/broad-catch-4xx", "ERR-5/broad-catch-no-traceback")

    found = sorted((v.rule, v.line) for v in check_ratchet.ast_violations("app/x.py", source, rules))
    assert found == [
        ("ERR-5/broad-catch-4xx", 5),
        ("ERR-5/broad-catch-4xx", 7),
        ("ERR-5/broad-catch-no-traceback", 10),
        ("ERR-5/broad-catch-no-traceback", 16),
        ("ERR-5/broad-catch-no-traceback", 20),
    ]


def test_function_length_counts_the_body_without_signature_or_docstring() -> None:
    limit = check_ratchet.MAX_FUNCTION_LINES
    params = "\n".join(f"    p{i}: int = {i}," for i in range(limit))
    doc = "\n".join("    text" for _ in range(limit))
    documented = f'def documented(\n{params}\n):\n    """Doc.\n{doc}\n    """\n    return 1\n'
    body = "\n".join(f"    x{i} = {i}" for i in range(limit + 1))
    long_body = f'def long_body():\n    """Doc."""\n{body}\n'
    rules = _rules("ORG-1/function-length")

    violations = check_ratchet.ast_violations("framework/x.py", documented + long_body, rules)
    assert [v.message for v in violations] == [f"long_body() is {limit + 1} lines"]


def test_function_length_and_module_size_limits() -> None:
    body = "\n".join(f"    x{i} = {i}" for i in range(check_ratchet.MAX_FUNCTION_LINES + 1))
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
    assert "Good example: config/environment.py:25" in out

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


def test_waived_count_may_rise_only_by_the_base_rules_drop_in_the_same_file() -> None:
    rule = check_ratchet.RULES["QRY-5/S608-waived"]
    baseline = {"QRY-5/S608": {"framework/x.py": 3}, "QRY-5/S608-waived": {"framework/x.py": 1}}

    # Two violations turned into reasoned waivers: base 3 -> 1, waived 1 -> 3, sum unchanged.
    converted = {"QRY-5/S608": {"framework/x.py": 1}, "QRY-5/S608-waived": {"framework/x.py": 3}}
    assert not check_ratchet._regressions(converted, baseline, [rule], ["framework/x.py"])

    # A new waiver on new code raises the sum and fails.
    added = {"QRY-5/S608": {"framework/x.py": 3}, "QRY-5/S608-waived": {"framework/x.py": 2}}
    assert check_ratchet._regressions(added, baseline, [rule], ["framework/x.py"]) == [(rule, "framework/x.py", 2, 1)]

    # A file without a base baseline gains no credit.
    fresh = {"QRY-5/S608-waived": {"framework/y.py": 1}}
    assert check_ratchet._regressions(fresh, baseline, [rule], ["framework/y.py"]) == [(rule, "framework/y.py", 1, 0)]


def test_multi_code_noqa_with_the_rule_reason_is_a_reasoned_waiver() -> None:
    source = textwrap.dedent(
        """
        import heavy  # noqa: I001, PLC0415  # LAYER-1: optional dependency loaded on demand
        import other  # noqa:I001,PLC0415 # LAYER-1: lazy
        import bare  # noqa: I001, PLC0415
        """
    )

    found = sorted(
        (v.rule, v.line)
        for v in check_ratchet.waiver_violations(
            "framework/x.py", source, {"LAYER-1/PLC0415", "LAYER-1/PLC0415-waived"}
        )
    )

    assert found == [("LAYER-1/PLC0415", 4), ("LAYER-1/PLC0415-waived", 2), ("LAYER-1/PLC0415-waived", 3)]


def test_new_file_may_take_over_violations_that_left_the_rest_of_the_diff() -> None:
    rule = check_ratchet.RULES["ERR-1/HTTPException"]
    baseline = {"ERR-1/HTTPException": {"app/old.py": 3, "app/stale.py": 2}}
    branch = check_ratchet.BranchFiles(new=frozenset({"app/new.py"}), other=frozenset({"app/old.py"}))

    # Two guards moved from old.py into a new sibling: the repo total is unchanged, so it passes.
    split = {"ERR-1/HTTPException": {"app/old.py": 1, "app/new.py": 2, "app/stale.py": 2}}
    moved = check_ratchet.move_credit([rule], baseline, split, branch)
    assert moved == {"ERR-1/HTTPException": {"app/new.py": 2}}
    assert not check_ratchet._regressions(split, baseline, [rule], ["app/old.py", "app/new.py"], moved)
    assert sum(split[rule.id].values()) <= sum(baseline[rule.id].values())

    # Adding one more than moved fails for the excess only.
    grown = {"ERR-1/HTTPException": {"app/old.py": 1, "app/new.py": 3, "app/stale.py": 2}}
    moved = check_ratchet.move_credit([rule], baseline, grown, branch)
    assert check_ratchet._regressions(grown, baseline, [rule], ["app/new.py"], moved) == [(rule, "app/new.py", 3, 2)]

    # Headroom in a file the branch does not touch (stale.py, already fixed but not --update'd) is no credit.
    untouched = {"ERR-1/HTTPException": {"app/old.py": 3, "app/new.py": 1, "app/stale.py": 0}}
    assert check_ratchet.move_credit([rule], baseline, untouched, branch) == {}

    # Credit only goes to new files; a modified file cannot absorb another file's drop.
    sideways = check_ratchet.BranchFiles(other=frozenset({"app/old.py", "app/stale.py"}))
    shifted = {"ERR-1/HTTPException": {"app/old.py": 2, "app/stale.py": 3}}
    assert check_ratchet.move_credit([rule], baseline, shifted, sideways) == {}


def test_a_drop_spent_on_a_waiver_is_not_also_move_credit() -> None:
    rule = check_ratchet.RULES["QRY-5/S608"]
    baseline = {"QRY-5/S608": {"framework/old.py": 2}}
    branch = check_ratchet.BranchFiles(new=frozenset({"framework/new.py"}), other=frozenset({"framework/old.py"}))
    current = {
        "QRY-5/S608": {"framework/old.py": 0, "framework/new.py": 2},
        "QRY-5/S608-waived": {"framework/old.py": 1},
    }
    assert check_ratchet.move_credit([rule], baseline, current, branch) == {"QRY-5/S608": {"framework/new.py": 1}}


def test_moving_code_into_a_new_file_passes_and_update_records_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    assert check_ratchet.main(["--regenerate"]) == 0

    _write(repo, "framework/a.py", "import os\nA = os.getenv('A')\n")
    _write(repo, "framework/b.py", "import os\nB = os.getenv('B')\n")
    branch = check_ratchet.BranchFiles(new=frozenset({"framework/b.py"}), other=frozenset({"framework/a.py"}))
    monkeypatch.setattr(check_ratchet, "branch_files", lambda: branch)

    # The move passes on credit, but main has no diff to credit after the merge: the baseline must record it first.
    assert check_ratchet.main([]) == 1
    assert "[CFG-1/env-access] framework/b.py: 1 violation(s), baseline records 0." in capsys.readouterr().out
    assert check_ratchet.main(["--paths", "framework/b.py"]) == 1  # pre-commit: a.py measured for the credit
    assert check_ratchet.main(["--update"]) == 0
    assert check_ratchet.load_baseline()["CFG-1/env-access"] == {"framework/a.py": 1, "framework/b.py": 1}
    assert check_ratchet.main([]) == 0
    assert check_ratchet.main(["--paths", "framework/b.py"]) == 0

    _write(repo, "framework/b.py", "import os\nB = os.getenv('B')\nC = os.getenv('C')\n")
    assert check_ratchet.main([]) == 1
    assert "[CFG-1/env-access] framework/b.py: 2 violation(s), baseline allows 1" in capsys.readouterr().out


def test_branch_files_classifies_added_renamed_and_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = {
        "merge-base": "base\n",
        "diff": (
            "A\tapp/added.py\nR087\tapp/before.py\tapp/after.py\nM\tapp/changed.py\nD\tapp/gone.py\nM\ttests/t.py\n"
        ),
        "ls-files": "framework/untracked.py\n",
    }
    monkeypatch.setattr(check_ratchet, "_git", lambda *args: outputs[args[0]])
    assert check_ratchet.branch_files() == check_ratchet.BranchFiles(
        new=frozenset({"app/added.py", "app/after.py", "framework/untracked.py"}),
        other=frozenset({"app/before.py", "app/changed.py", "app/gone.py"}),
    )
