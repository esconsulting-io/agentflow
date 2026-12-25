"""``scripts/af_rules.py``: run every rule, judge it against one baseline, explain and scaffold rules.

python scripts/af_rules.py                       # every rule of the `rules` job (CI, pre-commit)
python scripts/af_rules.py --paths agentflow_core/app/x.py      # only these files (Script rules that key on files too)
python scripts/af_rules.py --rule QRY-5          # one rulebook ID, or an exact rule ID; repeatable
python scripts/af_rules.py --report              # current counts per rule and directory
python scripts/af_rules.py --update              # lower counts after fixes; seed a new ratchet rule
python scripts/af_rules.py --explain ERR-4       # what a rule checks, why, how to fix, its examples
python scripts/af_rules.py --list                # every rule with mode and detector
python scripts/af_rules.py --new-rule ERR-9/thing  # scaffold rules/err_9_thing.py and its fixtures
python scripts/af_rules.py --hook                # Claude Code PostToolUse hook (stdin JSON)
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

from rules.engine import core, docs
from rules.engine.api import ALLOWED_SUFFIX, WAIVED_SUFFIX, Finding, Rule
from rules.engine.repo import Repo

BASELINE = Path("verification") / "rules_baseline.json"
RULES_JOB = "rules"


def select(rules: dict[str, Rule], wanted: list[str] | None) -> list[Rule]:
    if not wanted:
        return list(rules.values())
    chosen: dict[str, Rule] = {}
    for token in wanted:
        matches = [
            rule
            for rule_id, rule in rules.items()
            if rule_id == token or rule.rulebook == token or rule_id.removesuffix(WAIVED_SUFFIX) == token
        ]
        if not matches:
            raise SystemExit(f"no rule matches {token!r}; see `python scripts/af_rules.py --list`")
        chosen.update({rule.id: rule for rule in matches})
    # A -waived count is judged against its base rule's drop, so measure the base rule too, and vice versa.
    for rule_id in list(chosen):
        for twin in (rule_id.removesuffix(WAIVED_SUFFIX), rule_id + WAIVED_SUFFIX):
            if twin in rules:
                chosen.setdefault(twin, rules[twin])
    return list(chosen.values())


def _hook_files() -> list[str]:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return []
    tool_input = payload.get("tool_input") or {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    return [path] if path else []


def _render(
    repo: Repo,
    failures: list[tuple[Rule, str, int, int]],
    findings: list[Finding],
    baseline: dict,
    github: bool,
) -> str:
    by_key: dict[tuple[str, str], list[Finding]] = defaultdict(list)
    for finding in findings:
        by_key[(finding.rule, finding.baseline_key)].append(finding)
    changed = repo.changed_lines()
    out: list[str] = []
    advised: set[str] = set()
    block_totals: Counter[str] = Counter()
    for rule, _key, value, _limit in failures:
        if rule.mode == "block":
            block_totals[rule.id] += value
    headed: set[str] = set()
    for index, (rule, key, value, limit) in enumerate(failures):
        if rule.metric is not None:
            out.append(f"{key}:1 {rule.id} {value} lines, limit {limit}. {rule.title}.")
        elif rule.mode == "block":
            if rule.id not in headed:  # one header per block rule, however many files
                headed.add(rule.id)
                out.append(f"[{rule.id}] {rule.title}: {block_totals[rule.id]} violation(s); this rule allows none.")
        else:
            seed = "" if rule.id in baseline else " (new rule: `make rules-update` records today's count)"
            out.append(
                f"[{rule.id}] {key}: {value} violation(s), baseline allows {limit}. Remove {value - limit}.{seed}"
            )
        for finding in sorted(by_key[(rule.id, key)], key=lambda f: (f.path, f.line)):
            new = " <- changed on this branch" if finding.line in changed.get(finding.path, ()) else ""
            out.append(f"{finding.location()} {rule.id} {finding.message}{new}")
            if github and finding.path and (new or not changed):
                out.append(
                    f"::error file={finding.path},line={finding.line or 1},title={rule.id}::"
                    f"{finding.message}. {rule.fix}".replace("\n", " ")
                )
        last_of_rule = index + 1 == len(failures) or failures[index + 1][0].id != rule.id
        if last_of_rule and rule.id not in advised:
            advised.add(rule.id)
            out.append(f"  Fix: {rule.fix}" if rule.fix else "")
            if rule.example:
                out.append(f"  Good example: {rule.example}")
            out.append(f"  More: python scripts/af_rules.py --explain {rule.id.removesuffix(WAIVED_SUFFIX)}")
    return "\n".join(line for line in out if line)


def _report(current: core.Counts, selected: list[Rule]) -> None:
    for rule in selected:
        if rule.mode == "external":
            print(f"{rule.id}: external ({rule.detector.job})")  # type: ignore[union-attr]
            continue
        per_key = current.get(rule.id, {})
        if rule.metric is not None:
            print(f"{rule.id}: {len(per_key)} over {rule.metric}")
        else:
            print(f"{rule.id}: {sum(per_key.values())} in {len(per_key)} keys")
        per_dir: Counter[str] = Counter()
        for key, value in per_key.items():
            per_dir["/".join(key.split("/")[:2]) if "/" in key else key.split(".")[0]] += (
                1 if rule.metric is not None else value
            )
        for directory, value in per_dir.most_common(12):
            print(f"    {directory}: {value}")


def _debt(current: core.Counts, selected: list[Rule], findings: list[Finding]) -> None:
    """Zero debt is the target: a rule is done at count 0 in block mode. Allowed (cased) waivers are not debt."""
    allowed = Counter(f.rule.removesuffix(ALLOWED_SUFFIX) for f in findings if f.rule.endswith(ALLOWED_SUFFIX))
    rows = []
    for rule in selected:
        if rule.mode == "external" or rule.id.endswith(WAIVED_SUFFIX):
            continue
        waived = sum(current.get(rule.waived_id, {}).values()) if rule.counts_waivers else 0
        rows.append((rule.id, rule.mode, core.debt(rule, current), waived, allowed.get(rule.id, 0)))
    rows.sort(key=lambda row: (-(row[2] + row[3]), row[0]))
    width = max((len(row[0]) for row in rows), default=4)
    print(f"{'Rule':<{width}}  {'Mode':<7}  {'Debt':>6}  {'Waived':>6}  {'Allowed':>7}  Status")
    for rule_id, mode, count, waived, cased in rows:
        status = "done" if mode == "block" and not count else ("flip: make rules-update" if not count + waived else "")
        print(f"{rule_id:<{width}}  {mode:<7}  {count:>6}  {waived:>6}  {cased:>7}  {status}")
    open_rows = [row for row in rows if row[2] + row[3]]
    total = sum(row[2] + row[3] for row in open_rows)
    done = len(rows) - len(open_rows)
    print(f"\nDebt: {total} (violations plus uncased waivers) in {len(open_rows)} rule(s); {done} at 0.")


def _run_external(repo: Repo, rule: Rule) -> int:
    command = rule.detector.command  # type: ignore[union-attr]
    print(f"[{rule.id}] runs in CI job `{rule.detector.job}`: {command}")  # type: ignore[union-attr]
    return subprocess.run(shlex.split(command), cwd=repo.root, check=False).returncode  # noqa: S603 - argv from a rule file


def main(argv: list[str] | None = None, *, repo: Repo | None = None, rules: dict[str, Rule] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--paths", nargs="*", help="limit the check to these files or directories")
    parser.add_argument("--rule", action="append", help="a rule ID or a rulebook ID (all its rules); repeatable")
    parser.add_argument("--report", action="store_true", help="print current counts and exit 0")
    parser.add_argument("--debt", action="store_true", help="per rule: what is left before it is done; exit 0")
    parser.add_argument("--update", action="store_true", help="lower counts to current; seed new ratchet rules")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    parser.add_argument("--hook", action="store_true", help="Claude Code PostToolUse hook: edited file from stdin")
    parser.add_argument("--fast", action="store_true", help="skip whole-repo Script rules (per-file rules only)")
    parser.add_argument("--explain", metavar="ID", help="describe a rule (or every rule of a rulebook ID)")
    parser.add_argument("--list", action="store_true", help="list every rule")
    parser.add_argument("--new-rule", metavar="ID", help="scaffold rules/<slug>.py and fixtures for ID")
    parser.add_argument("--write-docs", action="store_true", help="regenerate docs/engineering/rules.md")
    parser.add_argument("--baseline", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    repo = repo or Repo()
    repo.reset()
    if args.new_rule:
        return docs.scaffold(repo.root, args.new_rule)
    rules = rules if rules is not None else core.load_rules()
    baseline_path = args.baseline or (repo.root / BASELINE)

    if args.list:
        for rule in rules.values():
            print(f"{rule.id:45} {rule.mode:8} {docs.detector_kind(rule):8} {rule.title}")
        return 0
    if args.explain:
        print(docs.explain(repo.root, select(rules, [args.explain]), core.load_baseline(baseline_path)))
        return 0
    if args.write_docs:
        target = repo.root / docs.CATALOG
        target.write_text(docs.catalog(repo.root, rules), encoding="utf-8")
        print(f"Wrote {docs.CATALOG}")
        return 0

    selected = select(rules, args.rule)
    explicit = bool(args.rule)
    externals = [rule for rule in selected if rule.mode == "external"]
    if explicit and externals and len(externals) == len({r.id for r in selected}):
        return max(_run_external(repo, rule) for rule in externals)
    selected = [rule for rule in selected if rule.mode != "external"]

    paths: set[str] | None = None
    if args.hook:
        paths = repo.expand(_hook_files())
        if not paths:
            return 0
    elif args.paths:
        paths = repo.expand(args.paths)
    full_tree = paths is None
    scripts = not (args.fast or args.hook)

    findings = core.collect(repo, selected, paths, scripts=scripts)
    syntax = [f for f in findings if f.rule == "syntax"]
    if syntax and not args.hook:
        for finding in syntax:
            print(f"{finding.location()} syntax {finding.message}", file=sys.stderr)
        return 1
    current = core.measure(findings, rules)

    if args.report:
        _report(current, selected)
        return 0
    if args.debt:
        _debt(current, selected, findings)
        return 0
    if args.regenerate:
        if not full_tree or explicit or not scripts:
            parser.error("--regenerate runs on the whole tree and every rule")
        core.write_baseline(baseline_path, current, rules)
        print(f"Wrote {baseline_path.relative_to(repo.root)}")
        return 0

    baseline = core.load_baseline(baseline_path)
    branch = repo.branch_files()
    moved: core.Counts = {}
    measured = set(paths) if paths is not None else None
    if measured is not None and any(path in measured for path in branch.new):
        # A new file's credit comes from drops elsewhere in the diff, so those files must be measured too.
        others = {p for p in branch.other - measured if (repo.root / p).is_file()}
        extra = core.measure(core.collect(repo, selected, others, scripts=False), rules)
        merged = {rule_id: {**extra.get(rule_id, {}), **current.get(rule_id, {})} for rule_id in rules}
        moved = core.move_credit(rules, selected, baseline, merged, branch)
    elif branch.new:
        moved = core.move_credit(rules, selected, baseline, current, branch)
    failures = core.regressions(current, baseline, selected, moved)

    if args.update:
        if not full_tree or explicit or not scripts:
            parser.error("--update runs on the whole tree and every rule")
        updated, changed, seeded = core.updated_baseline(rules, baseline, current, moved)
        for rule in core.finished_ratchets(rules, current):
            if not core.flip_to_block(repo.root, rule):
                print(f'{rule.id} is at 0: set mode="block" in {rule.source or "its rule file"}.')
                continue
            print(f"{rule.id} is at 0: flipped to block in {rule.source}.")
            rules[rule.id] = replace(rule, mode="block")
            rules.pop(rule.waived_id, None)
            for rule_id in (rule.id, rule.waived_id):
                changed += len(updated.pop(rule_id, {}))
        selected = [rules[rule.id] for rule in selected if rule.id in rules]
        core.write_baseline(baseline_path, updated, rules)
        print(f"Updated {changed} baseline entries.")
        for rule_id in seeded:
            print(f"Seeded {rule_id}: {sum(updated.get(rule_id, {}).values())} in {len(updated.get(rule_id, {}))}.")
        failures = core.regressions(current, updated, selected, moved)
        if failures:
            print("Not raised (fix these instead):", file=sys.stderr)
            print(_render(repo, failures, findings, updated, github=False), file=sys.stderr)
            return 1
        return 0

    if failures:
        stream = sys.stderr if args.hook else sys.stdout
        print(
            "Rules: these violations are over what verification/rules_baseline.json allows. Fix them; never raise "
            "the baseline by hand. Each line is `file:line RULE-ID message`.\n",
            file=stream,
        )
        print(_render(repo, failures, findings, baseline, github=bool(os.environ.get("GITHUB_ACTIONS"))), file=stream)
        return 2 if args.hook else 1

    # Move credit comes from this branch's diff, which main no longer has after the merge: a file that relies on it
    # passes here but fails on main unless --update has written the moved count into the baseline.
    unrecorded = core.unrecorded_moves(current, baseline, selected, moved)
    if unrecorded and not args.hook:
        print(
            "Rules: these new files hold violations moved from elsewhere in this diff, but the baseline does not "
            "record them yet, so main would fail after the merge. Run `make rules-update` and commit "
            "verification/rules_baseline.json.\n"
        )
        for rule, path, value, recorded in unrecorded:
            print(f"[{rule.id}] {path}: {value} violation(s), baseline records {recorded}.")
        return 1

    # A stale="error" ratchet holds one allowance per entry (an import edge): a fallen count must be recorded before
    # merge, or the freed room could be spent on a new violation. Script rules see the whole tree only without --paths.
    stale_keys = core.stale_entries(current, baseline, selected) if full_tree and scripts else []
    if stale_keys and not args.hook:
        print(
            "Rules: these baseline entries are stale (the count fell), and their rules do not keep stale room. Run "
            "`make rules-update` and commit verification/rules_baseline.json.\n"
        )
        for rule, key, now, recorded in stale_keys:
            print(f"[{rule.id}] {key}: {now} now, baseline records {recorded}.")
        return 1

    if full_tree and not explicit and scripts:
        unseeded = [r.id for r in selected if r.mode == "ratchet" and r.id not in baseline]
        stale = [rule_id for rule_id in baseline if rule_id not in rules]
        shrinkable = sum(
            1
            for rule_id, entries in baseline.items()
            for key, value in entries.items()
            if rule_id in rules and current.get(rule_id, {}).get(key, 0) < value
        )
        notes = []
        if shrinkable:
            notes.append(f"{shrinkable} baseline entries can shrink")
        if stale:
            notes.append(f"{len(stale)} baseline rule(s) no longer exist")
        if unseeded:
            notes.append(f"{len(unseeded)} rule(s) without a baseline yet")
        suffix = f" {'; '.join(notes)}: run `make rules-update`." if notes else ""
        print(f"Rules OK ({len(selected)} rules).{suffix}")
    elif not args.hook:
        print(f"Rules OK ({len(selected)} rules).")
    return 0


def legacy_gate(rule_ids: tuple[str, ...], argv: list[str] | None = None, *, description: str = "") -> int:
    """Entry point for an old ``scripts/check_*.py`` gate: run its rules under the engine.

    Accepts the old ``--root`` and ``--paths``; nothing else.
    """
    parser = argparse.ArgumentParser(description=description or "Deprecated: use scripts/af_rules.py.")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--paths", nargs="*")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    forwarded = [arg for rule_id in rule_ids for arg in ("--rule", rule_id)]
    if args.paths:
        forwarded += ["--paths", *args.paths]
    return main(forwarded, repo=Repo(args.root.resolve()) if args.root else None)
