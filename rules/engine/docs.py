"""Fixtures, ``--explain``, the generated rule catalog and the ``--new-rule`` scaffold.

Fixtures are the rule's examples and its tests at once. ``rules/fixtures/<slug>/bad/*.py`` must trigger the rule on
every line marked ``# expect: RULE-ID`` and nowhere else; ``good/*.py`` must not trigger it. A fixture's first line may
be ``# path: agentflow_core/x.py`` to check it as if it lived there (scopes and owner exemptions depend on the path).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from rules.engine.api import WAIVED_SUFFIX, AstGrep, External, Ruff, Rule, Script, Visitor

FIXTURES = Path("rules") / "fixtures"
CATALOG = Path("docs") / "engineering" / "rules.md"
_PATH_HEADER = re.compile(r"^#\s*path:\s*(\S+)\s*$")
_EXPECT = re.compile(r"#\s*expect:\s*(?P<ids>[A-Za-z0-9/_,\s-]+?)\s*$")


def slug(rule_id: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", rule_id.lower()).strip("_")


def detector_kind(rule: Rule) -> str:
    return {Ruff: "ruff", AstGrep: "ast-grep", Visitor: "visitor", Script: "script", External: "external"}[
        type(rule.detector)
    ]


@dataclass(frozen=True)
class Fixture:
    name: str
    kind: str  # "bad" or "good"
    path: str  # the virtual repo path it is checked at
    text: str

    def expected(self) -> list[tuple[int, str]]:
        found = []
        for number, line in enumerate(self.text.splitlines(), start=1):
            match = _EXPECT.search(line)
            if match:
                found.extend((number, rule_id.strip()) for rule_id in match.group("ids").split(",") if rule_id.strip())
        return sorted(found)


def default_fixture_path(rule: Rule) -> str:
    for candidate in (
        "agentflow_core/rules_fixture.py",
        "agentflow_core/app/rules_fixture.py",
        "tests/unit/test_rules_fixture.py",
    ):
        if rule.scope.matches(candidate):
            return candidate
    return "rules_fixture.py"


def fixtures(root: Path, rule: Rule) -> list[Fixture]:
    base = root / FIXTURES / rule.fixtures
    found = []
    for kind in ("bad", "good"):
        for file in sorted((base / kind).glob("*")):
            if not file.is_file():
                continue
            text = file.read_text(encoding="utf-8")
            first = text.splitlines()[0] if text else ""
            header = _PATH_HEADER.match(first)
            found.append(Fixture(file.name, kind, header.group(1) if header else default_fixture_path(rule), text))
    return found


def _strip_meta(text: str) -> str:
    lines = [line for line in text.splitlines() if not _PATH_HEADER.match(line)]
    return "\n".join(_EXPECT.sub("", line).rstrip() for line in lines).strip("\n")


def _scope_text(rule: Rule) -> str:
    include = ", ".join(rule.scope.include)
    exclude = f"; excluding {', '.join(rule.scope.exclude)}" if rule.scope.exclude else ""
    return include + exclude


def _detector_text(rule: Rule) -> str:
    detector = rule.detector
    if isinstance(detector, Ruff):
        extra = f" ({', '.join(detector.config)})" if detector.config else ""
        return f"ruff `{detector.code}`{extra}"
    if isinstance(detector, AstGrep):
        return f"ast-grep `{detector.rule}`"
    if isinstance(detector, External):
        return f"CI job `{detector.job}`: `{detector.command}`" + (
            f" (state: `{detector.baseline}`)" if detector.baseline else ""
        )
    return f"{detector_kind(rule)} in `{rule.source}`"


def _waiver_text(rule: Rule) -> str:
    if rule.waivers == "none" or rule.mode == "external":
        return "none"
    form = (
        f"`# noqa: {rule.detector.code}  # {rule.tag}[<case>]: <reason>`"
        if isinstance(rule.detector, Ruff)
        else f"`# allow[{rule.id}:<case>]: <reason>` on the line or the comment line above"
    )
    if rule.waiver_cases:
        cases = "; ".join(f"`{case}`: {why}" for case, why in sorted(rule.waiver_cases.items()))
        allowed = f"allowed cases: {cases}"
    else:
        allowed = "no allowed cases: every waiver is debt"
    debt = "counted in the shrink-only `-waived` ratchet" if rule.counts_waivers else "a violation"
    return f"{form}; {allowed}. A waiver without an allowed case is debt ({debt})."


def explain(root: Path, rules: list[Rule], baseline: dict) -> str:
    out = []
    for rule in rules:
        if rule.id.endswith(WAIVED_SUFFIX):
            continue
        entries = baseline.get(rule.id, {})
        out += [
            f"{rule.id} — {rule.title}",
            f"  rulebook:  {rule.rulebook} (catalog: {CATALOG}#{slug(rule.id)})",
            f"  mode:      {rule.mode}"
            + (f", baselined {sum(entries.values())} in {len(entries)} keys" if rule.mode == "ratchet" else ""),
            f"  detector:  {_detector_text(rule)}",
            f"  scope:     {_scope_text(rule)}",
            f"  waiver:    {_waiver_text(rule)}",
            f"  file:      {rule.source}",
        ]
        if rule.rationale:
            out.append(f"  why:       {rule.rationale}")
        if rule.fix:
            out.append(f"  fix:       {rule.fix}")
        if rule.example:
            out.append(f"  example:   {rule.example}")
        for fixture in fixtures(root, rule):
            label = "Bad" if fixture.kind == "bad" else "Good"
            out.append(f"\n  {label} ({FIXTURES / rule.fixtures / fixture.kind / fixture.name}):")
            out.extend(f"    {line}" for line in _strip_meta(fixture.text).splitlines())
        out.append("")
    return "\n".join(out)


def catalog(root: Path, rules: dict[str, Rule]) -> str:
    """``docs/engineering/rules.md``: every enforced rule with its examples, generated from the rule files."""
    out = [
        "# AgentFlow enforced rules",
        "",
        "<!-- Generated by `python scripts/af_rules.py --write-docs` from rules/*.py and rules/fixtures/. Do not edit;"
        " tests/unit/rules/test_rule_catalog.py fails when it is stale. -->",
        "",
        "Every rule here is checked by `make rules` (CI job `rules`), except `external` ones, which run as their own CI"
        " job. How to add one: [adding-a-rule.md](adding-a-rule.md). Design: [rules-engine.md](rules-engine.md).",
        "",
        "| Rule | Title | Mode | Detector |",
        "|---|---|---|---|",
    ]
    visible = [rule for rule in rules.values() if not rule.id.endswith(WAIVED_SUFFIX)]
    for rule in visible:
        out.append(f"| [{rule.id}](#{slug(rule.id)}) | {rule.title} | {rule.mode} | {detector_kind(rule)} |")
    for rule in visible:
        out += [
            "",
            f'<a id="{slug(rule.id)}"></a>',
            "",
            f"## {rule.id}: {rule.title}",
            "",
            f"- Mode: {rule.mode}{'' if rule.metric is None else f' (metric, limit {rule.metric})'}",
            f"- Detector: {_detector_text(rule)}",
            f"- Scope: {_scope_text(rule)}",
            f"- Waiver: {_waiver_text(rule)}",
        ]
        if rule.rationale:
            out.append(f"- Why: {rule.rationale}")
        if rule.fix:
            out.append(f"- Fix: {rule.fix}")
        if rule.example:
            out.append(f"- Good example in the tree: `{rule.example}`")
        for fixture in fixtures(root, rule):
            label = "Violation" if fixture.kind == "bad" else "Compliant"
            out += ["", f"{label} (`{fixture.path}`):", "", "```python", _strip_meta(fixture.text), "```"]
    return "\n".join(out) + "\n"


_TEMPLATE = '''"""{rule_id}: <one line: what this rule keeps out of the code>.

Rulebook: {rulebook}. Fixtures: rules/fixtures/{slug}/ (bad/ triggers the rule, good/ does not).
"""

from __future__ import annotations

from rules.engine.api import AstGrep, Rule

RULE = Rule(
    id="{rule_id}",
    title="<short noun phrase for the violation>",
    # Pick one detector: Ruff("CODE"), AstGrep({{"pattern": "..."}}), Visitor(check), Script(run).
    detector=AstGrep({{"pattern": "TODO_REPLACE_ME($$$ARGS)"}}, message="TODO_REPLACE_ME($$$ARGS)"),
    # "block" (the target) allows none. Only while the code still has violations: "ratchet", which baselines today's
    # count and lets it only shrink; `make rules-update` flips it back to "block" when the count reaches 0.
    mode="block",
    # Cases where a waiver is legitimate, if any: waiver_cases={{"case-slug": "when it applies"}}.
    fix="<what to write instead, concretely>",
    example="<path/to/good/example.py:LINE>",
    rationale="<why the rule exists, one or two sentences>",
)
'''

_BAD = """# path: agentflow_core/rules_fixture.py
TODO_REPLACE_ME(1)  # expect: {rule_id}
"""

_GOOD = """# path: agentflow_core/rules_fixture.py
replaced_properly(1)
"""


def scaffold(root: Path, rule_id: str) -> int:
    name = slug(rule_id)
    rule_file = root / "rules" / f"{name}.py"
    if rule_file.exists():
        print(f"{rule_file.relative_to(root)} already exists")
        return 1
    base = root / FIXTURES / name
    (base / "bad").mkdir(parents=True, exist_ok=True)
    (base / "good").mkdir(parents=True, exist_ok=True)
    rule_file.write_text(_TEMPLATE.format(rule_id=rule_id, rulebook=rule_id.split("/")[0], slug=name), encoding="utf-8")
    (base / "bad" / "example.py").write_text(_BAD.format(rule_id=rule_id), encoding="utf-8")
    (base / "good" / "example.py").write_text(_GOOD, encoding="utf-8")
    print(f"Created rules/{name}.py and {FIXTURES / name}/{{bad,good}}/example.py.")
    print("Next: write the detector and the examples, then `make rules-test` and `make rules-update`.")
    return 0
