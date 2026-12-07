"""Every per-file rule is tested by its own examples: ``bad/`` fires exactly where marked, ``good/`` never fires.

The same fixtures are what ``--explain`` and docs/engineering/rules.md show, so a rule's documentation is executable.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rules.engine import core, docs
from rules.engine.api import WAIVED_SUFFIX, Rule
from rules.engine.repo import ROOT, Repo

RULES = core.load_rules()
PER_FILE = [rule for rule in RULES.values() if rule.per_file and not rule.id.endswith(WAIVED_SUFFIX)]


def _family(rule: Rule) -> list[Rule]:
    return [RULES[rule_id] for rule_id in (rule.id, rule.waived_id) if rule_id in RULES]


def fixture_findings(rule: Rule, fixture: docs.Fixture, workdir: Path) -> list[tuple[int, str]]:
    target = workdir / fixture.path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(fixture.text, encoding="utf-8")
    findings = core.collect(Repo(workdir), _family(rule), {fixture.path}, scripts=False)
    return sorted((finding.line, finding.rule) for finding in findings)


CASES = [
    pytest.param(rule, fixture, id=f"{rule.id}:{fixture.kind}/{fixture.name}")
    for rule in PER_FILE
    for fixture in docs.fixtures(ROOT, rule)
]


@pytest.mark.parametrize(("rule", "fixture"), CASES)
def test_fixture(rule: Rule, fixture: docs.Fixture, tmp_path: Path) -> None:
    found = fixture_findings(rule, fixture, tmp_path)
    if fixture.kind == "bad":
        assert fixture.expected(), f"{fixture.name}: a bad fixture marks its violations with `# expect: {rule.id}`"
        assert found == fixture.expected()
    else:
        assert found == []


@pytest.mark.parametrize("rule", PER_FILE, ids=lambda rule: rule.id)
def test_every_per_file_rule_has_good_and_bad_examples(rule: Rule) -> None:
    kinds = {fixture.kind for fixture in docs.fixtures(ROOT, rule)}
    if rule.metric is not None:
        assert "good" in kinds  # a metric violation does not fit a fixture; test_engine generates one
    else:
        assert kinds == {"bad", "good"}, f"add rules/fixtures/{rule.fixtures}/bad/ and good/ examples"
