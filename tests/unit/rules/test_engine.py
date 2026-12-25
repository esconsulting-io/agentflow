"""The runner itself: modes, baseline, waivers, move credit, the CLI and the legacy wrapper."""

from __future__ import annotations

from dataclasses import replace
import io
import json
from pathlib import Path
import textwrap

import pytest

from rules.engine import cli, core, docs
from rules.engine.api import PRODUCTION, AstGrep, Finding, Rule, Script, SourceFile, Visitor, waived_companion
from rules.engine.repo import BranchFiles, Repo
from scripts import check_ratchet

RULES = core.load_rules()


class FakeRepo(Repo):
    """A temp checkout with a scripted branch diff and no git."""

    def __init__(self, root: Path, branch: BranchFiles | None = None) -> None:
        super().__init__(root)
        self.branch = branch or BranchFiles()

    def branch_files(self) -> BranchFiles:
        return self.branch

    def changed_lines(self) -> dict[str, set[int]]:
        return {}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRepo:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    (tmp_path / "verification").mkdir()
    return FakeRepo(tmp_path)


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


def _run(repo: FakeRepo, *argv: str, rules: dict[str, Rule] | None = None) -> int:
    return cli.main(list(argv), repo=repo, rules=RULES if rules is None else rules)


def _baseline(repo: FakeRepo) -> dict:
    return core.load_baseline(repo.root / cli.BASELINE)


def _family(*ids: str, ratchet: bool = False) -> dict[str, Rule]:
    """Real rules by ID, with their waiver twins. ``ratchet=True`` runs a block rule as a ratchet."""
    family = {rule_id: RULES[rule_id] for rule_id in RULES if rule_id.removesuffix("-waived") in ids}
    if ratchet:
        for rule_id in ids:
            rule = replace(RULES[rule_id], mode="ratchet")
            family[rule_id] = rule
            if rule.counts_waivers:
                family[rule.waived_id] = waived_companion(rule)
    return family


# Both rules block in production. Ratchet copies exercise the baseline and waiver mechanics.
S608_RATCHET = _family("QRY-5/S608", ratchet=True)
GENERIC_CODE_RATCHET = _family("ERR-1/generic-code", ratchet=True)


# ------------------------------------------------------------------------------------------------ ratchet


def test_ratchet_allows_shrinking_and_rejects_growth(repo: FakeRepo, capsys: pytest.CaptureFixture[str]) -> None:
    rules = _family("CFG-1/env-access", ratchet=True)
    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    assert _run(repo, "--regenerate", rules=rules) == 0
    assert _baseline(repo)["CFG-1/env-access"] == {"agentflow_core/a.py": 2}

    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\n")
    assert _run(repo, rules=rules) == 0
    assert "1 baseline entries can shrink" in capsys.readouterr().out

    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\nC = os.getenv('C')\n")
    assert _run(repo, rules=rules) == 1
    out = capsys.readouterr().out
    assert "[CFG-1/env-access] agentflow_core/a.py: 3 violation(s), baseline allows 2. Remove 1." in out
    assert "agentflow_core/a.py:4 CFG-1/env-access os.getenv" in out
    assert "Good example: agentflow_core/config/environment.py:25" in out
    assert "--explain CFG-1/env-access" in out

    _write(repo.root, "agentflow_core/new.py", "import os\nA = os.getenv('A')\n")
    assert _run(repo, "--paths", "agentflow_core/new.py", rules=rules) == 1


def test_update_lowers_and_never_raises(repo: FakeRepo) -> None:
    rules = _family("CFG-1/env-access", ratchet=True)
    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    _write(repo.root, "agentflow_core/b.py", "import os\nA = os.getenv('A')\n")
    assert _run(repo, "--regenerate", rules=rules) == 0

    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\n")
    _write(repo.root, "agentflow_core/b.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    _write(repo.root, "agentflow_core/c.py", "import os\nA = os.getenv('A')\n")
    assert _run(repo, "--update", rules=rules) == 1

    assert _baseline(repo)["CFG-1/env-access"] == {"agentflow_core/a.py": 1, "agentflow_core/b.py": 1}


def test_update_seeds_a_rule_the_baseline_has_never_seen(repo: FakeRepo, capsys: pytest.CaptureFixture[str]) -> None:
    env = _family("CFG-1/env-access", ratchet=True)
    _write(repo.root, "agentflow_core/a.py", "import os\nfrom config import settings\nA = os.getenv('A')\n")
    assert _run(repo, "--regenerate", rules=env) == 0

    both = {**env, **_family("CFG-1/settings-module-import", ratchet=True)}
    assert _run(repo, rules=both) == 1
    assert "new rule: `make rules-update` records today's count" in capsys.readouterr().out
    assert _run(repo, "--update", rules=both) == 0
    assert "Seeded CFG-1/settings-module-import: 1 in 1." in capsys.readouterr().out
    assert _baseline(repo)["CFG-1/settings-module-import"] == {"agentflow_core/a.py": 1}
    assert _run(repo, rules=both) == 0

    # Once seeded, the rule is an ordinary ratchet: a second update cannot raise it.
    _write(repo.root, "agentflow_core/b.py", "from config import settings\n")
    assert _run(repo, "--update", rules=both) == 1
    assert _baseline(repo)["CFG-1/settings-module-import"] == {"agentflow_core/a.py": 1}


def test_module_size_blocks_above_the_limit(repo: FakeRepo) -> None:
    rules = _family("ORG-1/module-size")
    _write(repo.root, "agentflow_core/module.py", "x = 1\n" * 2000)
    assert _run(repo, rules=rules) == 0
    _write(repo.root, "agentflow_core/module.py", "x = 1\n" * 2001)
    assert _run(repo, rules=rules) == 1


def test_metric_rule_allows_the_limit_or_the_baselined_value(repo: FakeRepo) -> None:
    rules = _family("ORG-1/module-size", ratchet=True)
    _write(repo.root, "agentflow_core/big.py", "x = 1\n" * 2100)
    _write(repo.root, "agentflow_core/ok.py", "x = 1\n" * 2000)
    assert _run(repo, "--regenerate", rules=rules) == 0
    assert _baseline(repo)["ORG-1/module-size"] == {"agentflow_core/big.py": 2100}

    _write(repo.root, "agentflow_core/big.py", "x = 1\n" * 2050)
    assert _run(repo, rules=rules) == 0
    assert _run(repo, "--update", rules=rules) == 0
    assert _baseline(repo)["ORG-1/module-size"] == {"agentflow_core/big.py": 2050}

    _write(repo.root, "agentflow_core/ok.py", "x = 1\n" * 2001)
    assert _run(repo, rules=rules) == 1
    _write(repo.root, "agentflow_core/ok.py", "x = 1\n" * 10)
    _write(repo.root, "agentflow_core/big.py", "x = 1\n" * 1990)
    assert _run(repo, "--update", rules=rules) == 0
    assert _baseline(repo)["ORG-1/module-size"] == {}


def test_ruff_rules_are_ratcheted(repo: FakeRepo, capsys: pytest.CaptureFixture[str]) -> None:
    _write(
        repo.root,
        "agentflow_core/q.py",
        """
        def query(cursor, table):
            cursor.execute(f"SELECT * FROM {table}")

        def lazy():
            import json
            return json
        """,
    )
    rules = {**_family("QRY-5/S608", ratchet=True), **_family("LAYER-1/PLC0415", ratchet=True)}
    current = core.measure(core.collect(repo, list(rules.values())), rules)
    assert current == {"QRY-5/S608": {"agentflow_core/q.py": 1}, "LAYER-1/PLC0415": {"agentflow_core/q.py": 1}}

    core.write_baseline(repo.root / cli.BASELINE, {}, rules)
    assert _run(repo, "--paths", "agentflow_core/q.py", "--rule", "QRY-5/S608", rules=rules) == 1
    assert "[QRY-5/S608] agentflow_core/q.py" in capsys.readouterr().out


def test_function_imports_block_except_for_documented_lazy_cases(repo: FakeRepo) -> None:
    rule = RULES["LAYER-1/PLC0415"]
    assert rule.mode == "block"
    _write(
        repo.root,
        "agentflow_core/export.py",
        """
        def workbook():
            import openpyxl  # noqa: PLC0415  # LAYER-1[optional-sdk]: load Excel support only for spreadsheet export
            return openpyxl.Workbook()
        """,
    )
    findings = core.collect(repo, [rule])
    assert [(finding.rule, finding.line) for finding in findings] == [("LAYER-1/PLC0415-allowed", 3)]
    assert _run(repo, rules={rule.id: rule}) == 0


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
        import a  # noqa: I001, PLC0415  # LAYER-1: optional dependency loaded on demand
        import b  # noqa:I001,PLC0415 # LAYER-1: lazy
        """
    )
    file = SourceFile("agentflow_core/x.py", source)
    found = sorted(
        (finding.rule, finding.line)
        for rule_id in ("QRY-5/S608", "ORG-1/C901", "LAYER-1/PLC0415", "ASYNC-1/ASYNC")
        for finding in core.ruff_waivers(
            file, {**RULES, **S608_RATCHET, **_family("ASYNC-1/ASYNC", "LAYER-1/PLC0415", ratchet=True)}[rule_id]
        )
    )
    assert found == [
        ("ASYNC-1/ASYNC-waived", 8),
        ("LAYER-1/PLC0415-waived", 4),
        ("LAYER-1/PLC0415-waived", 5),
        ("LAYER-1/PLC0415-waived", 11),
        ("LAYER-1/PLC0415-waived", 12),
        ("ORG-1/C901", 6),
        ("QRY-5/S608", 2),
        ("QRY-5/S608", 5),
        ("QRY-5/S608-waived", 3),
    ]


def test_allow_comment_waives_engine_rules_and_needs_a_reason() -> None:
    rule = GENERIC_CODE_RATCHET["ERR-1/generic-code"]
    source = textwrap.dedent(
        """
        from fastapi import HTTPException
        raise HTTPException(400)  # allow[ERR-1/generic-code]: framework-level 400 kept until the registry lands
        # allow[ERR-1/generic-code]: the comment line above also counts
        raise HTTPException(401)
        raise HTTPException(402)  # allow[ERR-1/generic-code]
        raise HTTPException(403)  # allow[ERR-2/error-frame]: a different rule
        raise HTTPException(404)  # migration-lint: allow ERR-1/generic-code legacy pragma form
        """
    )
    found = sorted(
        (finding.rule, finding.line, "needs a reason" in finding.message)
        for finding in core.check_file(rule, SourceFile("agentflow_core/app/x.py", source))
    )
    assert found == [
        ("ERR-1/generic-code", 6, True),
        ("ERR-1/generic-code", 7, False),
        ("ERR-1/generic-code-waived", 3, False),
        ("ERR-1/generic-code-waived", 5, False),
        ("ERR-1/generic-code-waived", 8, False),
    ]


def test_waived_count_may_rise_only_by_the_base_rules_drop_in_the_same_file() -> None:
    rule = S608_RATCHET["QRY-5/S608-waived"]
    baseline = {"QRY-5/S608": {"agentflow_core/x.py": 3}, "QRY-5/S608-waived": {"agentflow_core/x.py": 1}}

    # Two violations turned into reasoned waivers: base 3 -> 1, waived 1 -> 3, sum unchanged.
    converted = {"QRY-5/S608": {"agentflow_core/x.py": 1}, "QRY-5/S608-waived": {"agentflow_core/x.py": 3}}
    assert not core.regressions(converted, baseline, [rule])

    # A new waiver on new code raises the sum and fails.
    added = {"QRY-5/S608": {"agentflow_core/x.py": 3}, "QRY-5/S608-waived": {"agentflow_core/x.py": 2}}
    assert core.regressions(added, baseline, [rule]) == [(rule, "agentflow_core/x.py", 2, 1)]

    # A file without a base baseline gains no credit.
    fresh = {"QRY-5/S608-waived": {"agentflow_core/y.py": 1}}
    assert core.regressions(fresh, baseline, [rule]) == [(rule, "agentflow_core/y.py", 1, 0)]


# --------------------------------------------------------------------------------------------- move credit


def test_new_file_may_take_over_violations_that_left_the_rest_of_the_diff() -> None:
    rules = GENERIC_CODE_RATCHET
    rule = rules["ERR-1/generic-code"]
    baseline = {"ERR-1/generic-code": {"agentflow_core/app/old.py": 3, "agentflow_core/app/stale.py": 2}}
    branch = BranchFiles(new=frozenset({"agentflow_core/app/new.py"}), other=frozenset({"agentflow_core/app/old.py"}))

    # Two guards moved from old.py into a new sibling: the repo total is unchanged, so it passes.
    split = {
        "ERR-1/generic-code": {
            "agentflow_core/app/old.py": 1,
            "agentflow_core/app/new.py": 2,
            "agentflow_core/app/stale.py": 2,
        }
    }
    moved = core.move_credit(rules, [rule], baseline, split, branch)
    assert moved == {"ERR-1/generic-code": {"agentflow_core/app/new.py": 2}}
    assert not core.regressions(split, baseline, [rule], moved)

    # Adding one more than moved fails for the excess only.
    grown = {
        "ERR-1/generic-code": {
            "agentflow_core/app/old.py": 1,
            "agentflow_core/app/new.py": 3,
            "agentflow_core/app/stale.py": 2,
        }
    }
    moved = core.move_credit(rules, [rule], baseline, grown, branch)
    assert core.regressions(grown, baseline, [rule], moved) == [(rule, "agentflow_core/app/new.py", 3, 2)]

    # Headroom in a file the branch does not touch (stale.py, already fixed but not updated) is no credit.
    untouched = {
        "ERR-1/generic-code": {
            "agentflow_core/app/old.py": 3,
            "agentflow_core/app/new.py": 1,
            "agentflow_core/app/stale.py": 0,
        }
    }
    assert core.move_credit(rules, [rule], baseline, untouched, branch) == {}

    # Credit only goes to new files; a modified file cannot absorb another file's drop.
    sideways = BranchFiles(other=frozenset({"agentflow_core/app/old.py", "agentflow_core/app/stale.py"}))
    shifted = {"ERR-1/generic-code": {"agentflow_core/app/old.py": 2, "agentflow_core/app/stale.py": 3}}
    assert core.move_credit(rules, [rule], baseline, shifted, sideways) == {}

    # Files outside the rule's scope neither give nor take credit.
    tests_only = BranchFiles(new=frozenset({"tests/new.py"}), other=frozenset({"agentflow_core/app/old.py"}))
    assert core.move_credit(rules, [rule], baseline, {"ERR-1/generic-code": {"tests/new.py": 2}}, tests_only) == {}


def test_a_drop_spent_on_a_waiver_is_not_also_move_credit() -> None:
    rule = S608_RATCHET["QRY-5/S608"]
    baseline = {"QRY-5/S608": {"agentflow_core/old.py": 2}}
    branch = BranchFiles(new=frozenset({"agentflow_core/new.py"}), other=frozenset({"agentflow_core/old.py"}))
    current = {
        "QRY-5/S608": {"agentflow_core/old.py": 0, "agentflow_core/new.py": 2},
        "QRY-5/S608-waived": {"agentflow_core/old.py": 1},
    }
    rules = {**RULES, **S608_RATCHET}
    assert core.move_credit(rules, [rule], baseline, current, branch) == {"QRY-5/S608": {"agentflow_core/new.py": 1}}


def test_moving_code_into_a_new_file_passes_and_update_records_it(
    repo: FakeRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = _family("CFG-1/env-access", ratchet=True)
    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\nB = os.getenv('B')\n")
    assert _run(repo, "--regenerate", rules=rules) == 0

    _write(repo.root, "agentflow_core/a.py", "import os\nA = os.getenv('A')\n")
    _write(repo.root, "agentflow_core/b.py", "import os\nB = os.getenv('B')\n")
    repo.branch = BranchFiles(new=frozenset({"agentflow_core/b.py"}), other=frozenset({"agentflow_core/a.py"}))

    # The move passes on credit, but main has no diff to credit after the merge: the baseline must record it first.
    assert _run(repo, rules=rules) == 1
    assert "[CFG-1/env-access] agentflow_core/b.py: 1 violation(s), baseline records 0." in capsys.readouterr().out
    assert _run(repo, "--paths", "agentflow_core/b.py", rules=rules) == 1  # pre-commit: a.py is measured for the credit
    assert _run(repo, "--update", rules=rules) == 0
    assert _baseline(repo)["CFG-1/env-access"] == {"agentflow_core/a.py": 1, "agentflow_core/b.py": 1}
    assert _run(repo, rules=rules) == 0
    assert _run(repo, "--paths", "agentflow_core/b.py", rules=rules) == 0

    _write(repo.root, "agentflow_core/b.py", "import os\nB = os.getenv('B')\nC = os.getenv('C')\n")
    assert _run(repo, rules=rules) == 1
    assert "[CFG-1/env-access] agentflow_core/b.py: 2 violation(s), baseline allows 1" in capsys.readouterr().out


def test_branch_files_classifies_added_renamed_and_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = {
        "merge-base": "base\n",
        "diff": "A\tagentflow_core/app/added.py\nR087\tagentflow_core/app/before.py\tagentflow_core/app/after.py\n"
        "M\tagentflow_core/app/changed.py\nD\tagentflow_core/app/gone.py\n",
        "ls-files": "agentflow_core/untracked.py\n",
    }
    repo = Repo(tmp_path)
    monkeypatch.setattr(repo, "git", lambda *args: outputs[args[0]])
    assert repo.branch_files() == BranchFiles(
        new=frozenset({"agentflow_core/app/added.py", "agentflow_core/app/after.py", "agentflow_core/untracked.py"}),
        other=frozenset(
            {"agentflow_core/app/before.py", "agentflow_core/app/changed.py", "agentflow_core/app/gone.py"}
        ),
    )


# ------------------------------------------------------------------------------------------- modes, kinds


def _toy_rules(tmp_rule: Rule) -> dict[str, Rule]:
    rules = {tmp_rule.id: tmp_rule}
    if tmp_rule.counts_waivers:
        rules[tmp_rule.waived_id] = waived_companion(tmp_rule)
    return rules


def test_block_rule_allows_nothing_and_has_no_baseline(repo: FakeRepo, capsys: pytest.CaptureFixture[str]) -> None:
    rule = Rule(
        id="TEST-9/no-print",
        title="print() in production code",
        detector=Visitor(
            lambda file: (
                (n.lineno, "print(...)")
                for n in file.of(__import__("ast").Call)
                if getattr(n.func, "id", "") == "print"
            )
        ),
        mode="block",
        waiver_cases={"cli-banner": "the CLI entry point prints its own banner"},
        fix="Log instead.",
    )
    rules = _toy_rules(rule)
    _write(
        repo.root,
        "agentflow_core/a.py",
        "print(1)\nprint(2)  # allow[TEST-9/no-print:cli-banner]: CLI banner\n"
        "print(3)  # allow[TEST-9/no-print]: looked fine to me\nprint(4)  # allow[TEST-9/no-print:other]: nope\n",
    )
    assert _run(repo, "--regenerate", rules=rules) == 0
    assert _baseline(repo) == {}
    assert _run(repo, rules=rules) == 1
    out = capsys.readouterr().out
    assert "[TEST-9/no-print] print() in production code: 3 violation(s); this rule allows none." in out
    assert "agentflow_core/a.py:1 TEST-9/no-print print(...)" in out
    assert "agentflow_core/a.py:2" not in out  # names a case the rule declares: allowed, not debt
    assert "agentflow_core/a.py:3 TEST-9/no-print waiver is debt: the waiver names no case" in out
    assert "agentflow_core/a.py:4 TEST-9/no-print waiver is debt: case `other` is not one of this rule's cases" in out


def test_a_ratchet_counts_uncased_waivers_as_debt_and_cased_ones_as_allowed(repo: FakeRepo) -> None:
    rule = Rule(
        id="TEST-9/no-print",
        title="print() in production code",
        detector=Visitor(
            lambda file: (
                (n.lineno, "print(...)")
                for n in file.of(__import__("ast").Call)
                if getattr(n.func, "id", "") == "print"
            )
        ),
        mode="ratchet",
        waiver_cases={"cli-banner": "the CLI entry point prints its own banner"},
    )
    rules = _toy_rules(rule)
    _write(
        repo.root,
        "agentflow_core/a.py",
        "print(1)\nprint(2)  # allow[TEST-9/no-print:cli-banner]: banner\nprint(3)  # allow[TEST-9/no-print]: x\n",
    )
    findings = core.collect(Repo(repo.root), list(rules.values()))
    assert sorted((f.rule, f.line) for f in findings) == [
        ("TEST-9/no-print", 1),
        ("TEST-9/no-print-allowed", 2),
        ("TEST-9/no-print-waived", 3),
    ]
    assert _run(repo, "--regenerate", rules=rules) == 0
    assert _baseline(repo) == {
        "TEST-9/no-print": {"agentflow_core/a.py": 1},
        "TEST-9/no-print-waived": {"agentflow_core/a.py": 1},
    }


def _print_rule(**overrides: object) -> Rule:
    fields: dict = {
        "id": "TEST-9/no-print",
        "title": "print() in production code",
        "detector": Visitor(
            lambda file: (
                (n.lineno, "print(...)")
                for n in file.of(__import__("ast").Call)
                if getattr(n.func, "id", "") == "print"
            )
        ),
        "mode": "ratchet",
        "source": "rules/test_9_no_print.py",
    }
    return Rule(**{**fields, **overrides})


def test_update_flips_a_ratchet_at_zero_to_block_and_drops_its_baseline(
    repo: FakeRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    rule_file = (
        'from rules.engine.api import Rule\n_ID = "TEST-9/no-print"\n'
        'RULE = Rule(id=_ID, title="t", detector=None, mode="ratchet", fix="f")\n'
    )
    _write(repo.root, "rules/test_9_no_print.py", rule_file)
    rules = _toy_rules(_print_rule())
    _write(repo.root, "agentflow_core/a.py", "print(1)\nprint(2)  # allow[TEST-9/no-print]: legacy\n")
    assert _run(repo, "--regenerate", rules=rules) == 0
    assert _run(repo, "--update", rules=rules) == 0
    assert 'mode="ratchet"' in (repo.root / "rules/test_9_no_print.py").read_text()  # the waiver is still debt

    _write(repo.root, "agentflow_core/a.py", "x = 1\n")
    assert _run(repo, "--update", rules=rules) == 0
    assert "TEST-9/no-print is at 0: flipped to block in rules/test_9_no_print.py." in capsys.readouterr().out
    assert (repo.root / "rules/test_9_no_print.py").read_text() == rule_file.replace('"ratchet"', '"block"')
    assert _baseline(repo) == {}


def test_debt_report_counts_violations_and_uncased_waivers_not_cased_ones(
    repo: FakeRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    rules = _toy_rules(_print_rule(waiver_cases={"cli-banner": "the CLI prints its banner"}))
    _write(
        repo.root,
        "agentflow_core/a.py",
        "print(1)\nprint(2)  # allow[TEST-9/no-print:cli-banner]: banner\nprint(3)  # allow[TEST-9/no-print]: x\n",
    )
    assert _run(repo, "--debt", rules=rules) == 0
    out = capsys.readouterr().out
    assert "TEST-9/no-print  ratchet       1       1        1" in out
    assert "Debt: 2 (violations plus uncased waivers) in 1 rule(s); 0 at 0." in out


def test_no_ratchet_rule_sits_at_zero() -> None:
    """A ratchet at 0 is done: `make rules-update` flips it to block. Zero-debt rules never stay ratchets."""
    from rules.engine.repo import ROOT  # noqa: PLC0415 - local to this test

    baseline = core.load_baseline(ROOT / cli.BASELINE)
    idle = [
        rule.id
        for rule in RULES.values()
        if rule.mode == "ratchet"
        and not rule.id.endswith("-waived")
        and rule.id in baseline
        and not sum(baseline[rule.id].values())
        and not sum(baseline.get(rule.waived_id, {}).values())
    ]
    assert not idle, f"ratchet rules at 0; run `make rules-update` to flip them to block: {idle}"


def test_script_rules_key_on_things_that_are_not_files(repo: FakeRepo, capsys: pytest.CaptureFixture[str]) -> None:
    offenders = ["jobs.status", "runs.kind"]
    rule = Rule(
        id="DATA-9/toy-columns",
        title="toy column convention",
        detector=Script(lambda _repo: [Finding("", "", 0, "breaks the convention", key=name) for name in offenders]),
        mode="ratchet",
    )
    rules = _toy_rules(rule)
    assert _run(repo, "--regenerate", rules=rules) == 0
    assert _baseline(repo)["DATA-9/toy-columns"] == {"jobs.status": 1, "runs.kind": 1}
    offenders.append("agents.mode")
    assert _run(repo, rules=rules) == 1
    assert "agents.mode DATA-9/toy-columns breaks the convention" in capsys.readouterr().out
    offenders[:] = ["jobs.status"]
    assert _run(repo, "--update", rules=rules) == 0
    assert _baseline(repo)["DATA-9/toy-columns"] == {"jobs.status": 1}
    # --fast (and the hook) skip whole-repo rules.
    offenders.append("agents.mode")
    assert _run(repo, "--fast", rules=rules) == 0


def test_stale_error_ratchet_fails_until_update_drops_the_fallen_entry(
    repo: FakeRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    offenders = ["a -> b", "c -> d"]
    detector = Script(lambda _repo: [Finding("", "", 0, "upward import", key=name) for name in offenders])
    strict = Rule(id="LAYER-9/toy-edges", title="toy edges", detector=detector, mode="ratchet", stale="error")
    rules = _toy_rules(strict)
    assert _run(repo, "--regenerate", rules=rules) == 0
    offenders[:] = ["a -> b"]
    assert _run(repo, rules=rules) == 1
    assert "[LAYER-9/toy-edges] c -> d: 0 now, baseline records 1." in capsys.readouterr().out
    assert _run(repo, "--update", rules=rules) == 0
    assert _baseline(repo)["LAYER-9/toy-edges"] == {"a -> b": 1}
    assert _run(repo, rules=rules) == 0
    # The default keeps the old behaviour: a fallen count passes and only suggests the update.
    lenient = _toy_rules(replace(strict, stale="note"))
    offenders[:] = []
    assert _run(repo, rules=lenient) == 0


def test_ast_grep_rule_matches_structure_and_fills_metavariables(repo: FakeRepo) -> None:
    rule = Rule(
        id="ERR-9/str-detail",
        title="raw exception text in an HTTP detail",
        detector=AstGrep({"pattern": "HTTPException($$$, detail=str($E))"}, message="detail=str($E)"),
    )
    file = SourceFile(
        "agentflow_core/app/x.py",
        "try:\n    pass\nexcept ValueError as exc:\n    raise HTTPException(400, detail=str(exc))\n"
        "raise HTTPException(400, detail='safe')\n",
    )
    assert [(f.line, f.message) for f in core.check_file(rule, file)] == [(4, "detail=str(exc)")]


@pytest.mark.parametrize("ratchet", [True, False])
def test_hook_mode_reports_to_claude_with_exit_2(
    repo: FakeRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ratchet: bool
) -> None:
    rules = GENERIC_CODE_RATCHET if ratchet else _family("ERR-1/generic-code")
    core.write_baseline(repo.root / cli.BASELINE, {}, rules)
    _write(
        repo.root,
        "agentflow_core/app/x.py",
        "from fastapi import HTTPException\n\ndef f():\n    raise HTTPException(400)\n",
    )
    payload = {"tool_name": "Edit", "tool_input": {"file_path": str(repo.root / "agentflow_core/app" / "x.py")}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    assert _run(repo, "--hook", rules=rules) == 2
    error = capsys.readouterr().err
    if ratchet:
        assert "[ERR-1/generic-code] agentflow_core/app/x.py" in error
    else:
        assert "this rule allows none" in error
        assert "agentflow_core/app/x.py:4 ERR-1/generic-code" in error

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"file_path": str(repo.root / "x.md")}})))
    assert _run(repo, "--hook", rules=rules) == 0


def test_rule_selection_by_rulebook_id_pulls_in_waiver_twins() -> None:
    chosen = {rule.id for rule in cli.select(RULES, ["QRY-5"])}
    assert chosen == {"QRY-5/S608", "QRY-5/formatted-sql"}
    with pytest.raises(SystemExit):
        cli.select(RULES, ["NOPE-1"])


def test_scope_globs() -> None:
    assert PRODUCTION.matches("agentflow_core/services/x.py")
    assert PRODUCTION.matches("agentflow_core/main.py")
    assert not PRODUCTION.matches("tests/unit/test_x.py")
    assert not PRODUCTION.matches("agentflow_core/tests/x.py")
    assert not PRODUCTION.matches("agentflow_core/migrations/versions/0001_x.py")
    assert not PRODUCTION.matches("scripts/check_ratchet.py")
    assert not PRODUCTION.matches("agentflow_core/x.md")
    scoped = PRODUCTION.but(exclude=["agentflow_core/config/**", "agentflow_core/database/tenant_provisioning*"])
    assert not scoped.matches("agentflow_core/config/settings.py")
    assert not scoped.matches("agentflow_core/database/tenant_provisioning_jobs.py")
    assert scoped.matches("agentflow_core/database/connection.py")


def test_scaffold_creates_a_rule_that_loads_and_documents_itself(tmp_path: Path) -> None:
    (tmp_path / "rules").mkdir()
    assert docs.scaffold(tmp_path, "ERR-9/raw-text") == 0
    assert (tmp_path / "rules" / "err_9_raw_text.py").is_file()
    assert (tmp_path / "rules" / "fixtures" / "err_9_raw_text" / "bad" / "example.py").is_file()
    assert docs.scaffold(tmp_path, "ERR-9/raw-text") == 1
    namespace: dict = {}
    exec((tmp_path / "rules" / "err_9_raw_text.py").read_text(), namespace)  # noqa: S102 - our own template
    assert namespace["RULE"].id == "ERR-9/raw-text"


def test_every_rule_explains_itself() -> None:
    from rules.engine.repo import ROOT  # noqa: PLC0415 - local to this test

    text = docs.explain(ROOT, list(RULES.values()), {})
    for rule_id, rule in RULES.items():
        if not rule_id.endswith("-waived"):
            assert f"{rule_id} — {rule.title}" in text


# ------------------------------------------------------------------------------------------ legacy wrapper


def test_check_ratchet_wrapper_translates_to_the_engine() -> None:
    assert check_ratchet.translate(["--update"]) == ["--update"]
    assert check_ratchet.translate(["--report", "--rule", "QRY-5/S608", "--paths", "framework"]) == [
        "--report",
        "--paths",
        "framework",
        "--rule",
        "QRY-5/S608",
    ]
    bare = check_ratchet.translate([])
    assert bare.count("--rule") == len(check_ratchet.LEGACY_RULES)
    assert set(check_ratchet.LEGACY_RULES) <= set(RULES)
