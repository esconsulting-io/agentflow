from rules.engine import core, docs
from rules.engine.repo import ROOT


def test_rule_catalog_is_generated_from_the_rule_files() -> None:
    expected = docs.catalog(ROOT, core.load_rules())
    actual = (ROOT / docs.CATALOG).read_text(encoding="utf-8")
    assert actual == expected, "run `python scripts/af_rules.py --write-docs` and commit docs/engineering/rules.md"


def test_checked_in_baseline_has_exactly_the_ratchet_rules() -> None:
    rules = core.load_rules()
    baseline = core.load_baseline(ROOT / "verification" / "rules_baseline.json")
    assert set(baseline) == {rule_id for rule_id, rule in rules.items() if rule.mode == "ratchet"}
