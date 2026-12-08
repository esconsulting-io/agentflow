from pathlib import Path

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


def test_every_ratchet_rule_can_be_flipped_to_block(tmp_path: Path) -> None:
    """`--update` flips a ratchet that reaches 0 by rewriting its own `mode="ratchet"` literal."""
    stuck = []
    for rule in core.load_rules().values():
        if rule.mode != "ratchet" or rule.id.endswith("-waived"):
            continue
        root = tmp_path / rule.id.replace("/", "_")
        copy = root / rule.source
        copy.parent.mkdir(parents=True)
        copy.write_text((ROOT / rule.source).read_text(encoding="utf-8"), encoding="utf-8")
        if not core.flip_to_block(root, rule):
            stuck.append(rule.id)
    assert stuck == [], f"{stuck}: give each Rule(...) its own literal id= and mode= so `af_rules --update` can flip it"
