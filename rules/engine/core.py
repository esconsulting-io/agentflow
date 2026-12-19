"""Load rule files, run their detectors, apply waivers, and judge the counts against the baseline."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import importlib
import json
import multiprocessing
from multiprocessing.context import SpawnContext
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from rules.engine.api import (
    WAIVED_SUFFIX,
    AstGrep,
    External,
    Finding,
    Ruff,
    Rule,
    Script,
    SourceFile,
    Visitor,
    waived_companion,
)
from rules.engine.repo import ROOT, BranchFiles, Repo

RULES_DIR = ROOT / "rules"
_RULE_ID = re.compile(r"^[A-Z]+-\d+/[A-Za-z0-9][A-Za-z0-9-]*$")

Counts = dict[str, dict[str, int]]


# ----------------------------------------------------------------------------------------------- loading


def rule_modules(rules_dir: Path = RULES_DIR) -> list[str]:
    return sorted(path.stem for path in rules_dir.glob("*.py") if not path.stem.startswith("_"))


def load_rules(rules_dir: Path = RULES_DIR) -> dict[str, Rule]:
    """Every rule declared in ``rules/*.py`` (``RULE`` or ``RULES``), plus each counted rule's ``-waived`` twin."""
    loaded: dict[str, Rule] = {}
    for name in rule_modules(rules_dir):
        module = importlib.import_module(f"rules.{name}")
        declared = list(getattr(module, "RULES", ())) + ([module.RULE] if hasattr(module, "RULE") else [])
        if not declared:
            raise ValueError(f"rules/{name}.py declares neither RULE nor RULES")
        for rule in declared:
            rule = replace(rule, source=f"rules/{name}.py", fixtures=rule.fixtures or name)
            if not _RULE_ID.match(rule.id) and rule.id != "syntax":
                raise ValueError(f"rules/{name}.py: rule id {rule.id!r} is not <RULEBOOK-ID>/<slug>")
            if rule.id in loaded:
                raise ValueError(f"rule {rule.id} is declared twice ({loaded[rule.id].source}, {rule.source})")
            loaded[rule.id] = rule
            if rule.counts_waivers:
                loaded[rule.waived_id] = waived_companion(rule)
    return loaded


def base_rule(rules: dict[str, Rule], rule_id: str) -> Rule | None:
    """For a ``-waived`` twin, the rule it waives."""
    return rules.get(rule_id.removesuffix(WAIVED_SUFFIX)) if rule_id.endswith(WAIVED_SUFFIX) else None


# -------------------------------------------------------------------------------------------- waivers

_NOQA = re.compile(r"#\s*noqa:\s*(?P<codes>[A-Z]+[0-9]*(?:\s*,\s*[A-Z]+[0-9]*)*)(?P<rest>.*)$")
_ALLOW = re.compile(
    r"#\s*(?:allow\[(?P<id>[^\]:]+)(?::(?P<case>[a-z0-9-]+))?\]:?"
    r"|migration-lint:\s*allow\s+(?P<legacy>[A-Z]+-\d+/[A-Za-z0-9-]+))(?P<reason>.*)$"
)


def _reasoned(text: str) -> bool:
    return bool(re.search(r"\w", text.strip(" :-—#")))


def _waiver(rule: Rule, path: str, line: int, case: str | None, key: str = "") -> Finding | None:
    """What a reasoned waiver for ``rule`` becomes: allowed (names a declared case), debt (counted in the ``-waived``
    twin while the rule is a ratchet), or a violation (a debt waiver on a blocking rule). ``None``: nothing to count."""
    if case and case in rule.waiver_cases:
        return Finding(rule.allowed_id, path, line, f"allowed: {case}", key)
    if rule.counts_waivers:
        return Finding(rule.waived_id, path, line, "waived with reason", key)
    cases = ", ".join(sorted(rule.waiver_cases)) or "none declared"
    named = f"case `{case}` is not one of this rule's cases" if case else "the waiver names no case"
    return Finding(rule.id, path, line, f"waiver is debt: {named} (allowed cases: {cases})", key)


def ruff_waivers(file: SourceFile, rule: Rule) -> list[Finding]:
    """``# noqa: CODE`` comments for a ruff-backed rule. Ruff silences the site, so the engine counts it: with the
    rule's reason tag it is a waiver (``# TAG[case]: why`` names an allowed case), without it a violation."""
    assert isinstance(rule.detector, Ruff)
    prefix, tag = rule.detector.code, rule.tag
    found: list[Finding] = []
    for number, line in enumerate(file.lines, start=1):
        match = _NOQA.search(line)
        if match is None:
            continue
        waived = [code.strip() for code in match.group("codes").split(",") if code.strip().startswith(prefix)]
        if not waived:
            continue
        reason = re.search(rf"#\s*{re.escape(tag)}(?:\[(?P<case>[a-z0-9-]+)\])?:\s*\S", match.group("rest"))
        if reason is not None and rule.waivers != "none":
            finding = _waiver(rule, file.path, number, reason.group("case"))
            if finding is not None:
                found.append(finding)
        else:
            found.append(Finding(rule.id, file.path, number, f"noqa {', '.join(waived)} without a `{tag}:` reason"))
    return found


def allow_comment(file: SourceFile, line: int, rule_id: str) -> tuple[bool, bool, str | None]:
    """(an allow comment for ``rule_id`` is on ``line`` or a comment line above it, it gives a reason, its case)."""
    candidates = []
    if 0 < line <= len(file.lines):
        candidates.append(file.lines[line - 1])
    index = line - 2
    while index >= 0 and file.lines[index].strip().startswith("#"):
        candidates.append(file.lines[index])
        index -= 1
    for text in candidates:
        for match in _ALLOW.finditer(text):
            named = match.group("id") or match.group("legacy")
            if named and named.strip() == rule_id:
                return True, _reasoned(match.group("reason")), match.group("case")
    return False, False, None


def apply_allow_comments(findings: list[Finding], rule: Rule, file: SourceFile | None) -> list[Finding]:
    if file is None or rule.waivers == "none" or isinstance(rule.detector, Ruff):
        return findings
    kept: list[Finding] = []
    for finding in findings:
        allowed, reasoned, case = allow_comment(file, finding.line, rule.id)
        if not allowed:
            kept.append(finding)
        elif not reasoned:
            kept.append(replace(finding, message=f"{finding.message} (allow[{rule.id}] needs a reason)"))
        else:
            waiver = _waiver(rule, finding.path, finding.line, case, finding.key)
            if waiver is not None:
                kept.append(waiver)
    return kept


# -------------------------------------------------------------------------------------------- detectors


def _as_findings(rule: Rule, path: str, hits: Iterable[Finding | tuple[int, str]]) -> list[Finding]:
    out = []
    for hit in hits:
        if isinstance(hit, Finding):
            out.append(hit if hit.rule == rule.id else replace(hit, rule=rule.id))
        else:
            line, message = hit
            out.append(Finding(rule.id, path, line, message))
    return out


def ruff_command() -> list[str] | None:
    explicit = os.environ.get("RUFF")
    if explicit:
        return [explicit]
    venv_ruff = ROOT / ".venv" / "bin" / "ruff"
    if venv_ruff.exists():
        return [str(venv_ruff)]
    found = shutil.which("ruff")
    if found:
        return [found]
    return [sys.executable, "-m", "ruff"]


def run_ruff(repo: Repo, rules: list[Rule], files_by_rule: dict[str, list[str]]) -> list[Finding]:
    ruff_rules = [rule for rule in rules if isinstance(rule.detector, Ruff) and files_by_rule.get(rule.id)]
    if not ruff_rules:
        return []
    files = sorted({path for rule in ruff_rules for path in files_by_rule[rule.id]})
    configs = sorted({option for rule in ruff_rules for option in rule.detector.config})  # type: ignore[union-attr]
    codes = sorted({rule.detector.code for rule in ruff_rules})  # type: ignore[union-attr]
    command = ruff_command()
    assert command is not None
    args = [*command, "check", "--no-fix", "--exit-zero", "--output-format=json", "--select", ",".join(codes)]
    for option in configs:
        args += ["--config", option]
    result = subprocess.run([*args, *files], cwd=repo.root, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise SystemExit(f"ruff failed ({result.returncode}):\n{result.stderr}")
    wanted = {rule.id: set(files_by_rule[rule.id]) for rule in ruff_rules}
    found: list[Finding] = []
    for item in json.loads(result.stdout or "[]"):
        code = item["code"] or ""
        relative = Path(item["filename"]).resolve().relative_to(repo.root).as_posix()
        for rule in ruff_rules:
            if code.startswith(rule.detector.code) and relative in wanted[rule.id]:  # type: ignore[union-attr]
                found.append(Finding(rule.id, relative, item["location"]["row"], f"{code} {item['message']}"))
    return found


def run_ast_grep(rule: Rule, file: SourceFile) -> list[Finding]:
    detector = rule.detector
    assert isinstance(detector, AstGrep)
    try:
        from ast_grep_py import SgRoot  # noqa: PLC0415  # LAYER-1: optional engine dependency, loaded on first use
    except ImportError as exc:  # pragma: no cover - environment problem
        raise SystemExit("ast-grep-py is not installed; run `uv sync`") from exc
    config: dict = {"rule": detector.rule}
    if detector.constraints:
        config["constraints"] = detector.constraints
    found = []
    for match in SgRoot(file.source, "python").root().find_all(config):  # pyright: ignore[reportArgumentType]
        message = detector.message or rule.title

        def substitute(m: re.Match[str], match=match) -> str:
            node = match.get_match(m.group(1))
            return node.text() if node is not None else m.group(0)

        message = re.sub(r"\$([A-Z_][A-Z0-9_]*)", substitute, message)
        found.append(Finding(rule.id, file.path, match.range().start.line + 1, " ".join(message.split())[:200]))
    return found


def check_file(rule: Rule, file: SourceFile) -> list[Finding]:
    """Run one per-file rule over one parsed file, waivers applied."""
    detector = rule.detector
    if isinstance(detector, Visitor):
        findings = _as_findings(rule, file.path, detector.check(file))
    elif isinstance(detector, AstGrep):
        findings = run_ast_grep(rule, file)
    elif isinstance(detector, Ruff):
        return ruff_waivers(file, rule)  # ruff itself runs once, batched, in collect()
    else:
        return []
    return apply_allow_comments(findings, rule, file)


def _check_one(repo: Repo, path: str, rules: list[Rule]) -> list[Finding]:
    file = repo.source(path)
    try:
        file.tree  # noqa: B018 - parse once, here, so a syntax error is reported once
    except SyntaxError as exc:
        return [Finding("syntax", path, exc.lineno or 1, f"cannot parse: {exc.msg}")]
    found: list[Finding] = []
    for rule in rules:
        found.extend(check_file(rule, file))
    return found


# Worker state, set once per pool worker by ``_init_worker``.
_WORKER: tuple[Repo, dict[str, Rule]] | None = None


def pool_context() -> SpawnContext:
    """Pool workers are spawned, never forked. ``fork`` copies a process that pytest plugins (ddtrace's native
    telemetry runtime among them) have filled with threads, and on macOS ``fork()`` itself can hang for good in a
    plugin's at-fork handler. A spawned worker starts a fresh interpreter, imports the rules and reads the files."""
    return multiprocessing.get_context("spawn")


def _init_worker(root: Path) -> None:
    global _WORKER
    _WORKER = (Repo(root), load_rules())


def _check_chunk(chunk: list[tuple[str, list[str], str | None]]) -> list[Finding]:
    """``chunk``: (path, rule ids, the parent's cached source or None to read the file)."""
    assert _WORKER is not None
    repo, rules = _WORKER
    found: list[Finding] = []
    for path, rule_ids, source in chunk:
        if source is not None:
            repo.add_source(path, source)
        found.extend(_check_one(repo, path, [rules[rule_id] for rule_id in rule_ids]))
    return found


def _catalog_rules(rules: Iterable[Rule]) -> bool:
    """Whether every rule is the one ``rules/`` declares, so a spawned worker can load it by id."""
    catalog = load_rules()
    return all(catalog.get(rule.id) == rule for rule in rules)


def _run_script(repo: Repo, rule: Rule, paths: set[str] | None) -> list[Finding]:
    """Run one whole-repo rule, limited to ``paths``, waivers applied."""
    detector = rule.detector
    assert isinstance(detector, Script)
    found: list[Finding] = []
    for finding in detector.run(repo):
        finding = finding if finding.rule == rule.id else replace(finding, rule=rule.id)
        if paths is not None and finding.path not in paths:
            continue
        file = None
        if finding.path.endswith(".py") and finding.line and (repo.root / finding.path).is_file():
            file = repo.source(finding.path)
        found.extend(apply_allow_comments([finding], rule, file))
    return found


def _run_script_in_worker(rule_id: str, paths: set[str] | None) -> list[Finding]:
    assert _WORKER is not None
    repo, rules = _WORKER
    return _run_script(repo, rules[rule_id], paths)


def _check_tree(
    repo: Repo, by_file: dict[str, list[Rule]], scripts: list[Rule], only: set[str] | None
) -> list[Finding]:
    """Run per-file rules, parsing each file once, and the whole-repo ``scripts``. Large runs fan out to spawned
    workers (parsing dominates)."""
    paths = sorted(by_file)
    workers = min(os.cpu_count() or 1, 8)
    used = {rule.id: rule for rules in (*by_file.values(), scripts) for rule in rules}.values()
    if len(paths) < 200 or workers < 2 or not _catalog_rules(used):
        repo.preload(paths)
        found = [finding for path in paths for finding in _check_one(repo, path, by_file[path])]
        return found + [finding for rule in scripts for finding in _run_script(repo, rule, only)]
    cached = repo.cached_sources()
    items = [(path, [rule.id for rule in by_file[path]], cached.get(path)) for path in paths]
    chunks = [items[index :: workers * 4] for index in range(workers * 4)]
    pool = ProcessPoolExecutor(workers, mp_context=pool_context(), initializer=_init_worker, initargs=(repo.root,))
    # A whole-repo rule reads any file, so it runs here when this process serves sources that are not on disk.
    pooled = [] if cached else scripts
    with pool:
        # Whole-repo rules first: the longest one would otherwise start last and run alone.
        script_runs = [pool.submit(_run_script_in_worker, rule.id, only) for rule in pooled]
        found = [finding for chunk in pool.map(_check_chunk, chunks) for finding in chunk]
        found += [finding for run in script_runs for finding in run.result()]
    return found + [finding for rule in scripts[len(pooled) :] for finding in _run_script(repo, rule, only)]


def collect(repo: Repo, rules: list[Rule], paths: set[str] | None = None, *, scripts: bool = True) -> list[Finding]:
    """Every finding of ``rules`` (base rules only; ``-waived`` twins come from their base), limited to ``paths``."""
    base = [rule for rule in rules if not rule.id.endswith(WAIVED_SUFFIX) and not isinstance(rule.detector, External)]
    files_by_rule: dict[str, list[str]] = {}
    for rule in base:
        if rule.per_file:
            listed = repo.files(rule.scope)
            files_by_rule[rule.id] = [p for p in listed if p in paths] if paths is not None else listed
    findings: list[Finding] = run_ruff(repo, base, files_by_rule)
    by_file: dict[str, list[Rule]] = defaultdict(list)
    for rule in base:
        for path in files_by_rule.get(rule.id, ()):
            by_file[path].append(rule)
    whole_repo = [rule for rule in base if scripts and isinstance(rule.detector, Script)]
    return findings + _check_tree(repo, by_file, whole_repo, paths)


def measure(findings: list[Finding], rules: dict[str, Rule]) -> Counts:
    """Per rule, per key: the violation count, or the measured value for metric rules."""
    counts: Counts = defaultdict(dict)
    tallies: Counter[tuple[str, str]] = Counter()
    for finding in findings:
        rule = rules.get(finding.rule)
        if rule is None:
            continue
        if rule.metric is not None:
            counts[rule.id][finding.baseline_key] = int(finding.value or 0)
        else:
            tallies[(finding.rule, finding.baseline_key)] += 1
    for (rule_id, key), count in tallies.items():
        counts[rule_id][key] = count
    return counts


# ------------------------------------------------------------------------------------------- baseline


def load_baseline(path: Path) -> Counts:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))["rules"]


def debt(rule: Rule, current: Counts) -> int:
    """What still stands between the rule and done: violations (keys over the limit, for metric rules)."""
    values = current.get(rule.id, {}).values()
    if rule.metric is not None:
        return sum(1 for value in values if value > rule.metric)
    return sum(values)


def finished_ratchets(rules: dict[str, Rule], current: Counts) -> list[Rule]:
    """Ratchet rules with no violations and no uncased waivers left: they are done and belong in block mode."""
    return [
        rule
        for rule in rules.values()
        if rule.mode == "ratchet"
        and not rule.id.endswith(WAIVED_SUFFIX)
        and debt(rule, current) == 0
        and not (rule.counts_waivers and sum(current.get(rule.waived_id, {}).values()))
    ]


def flip_to_block(root: Path, rule: Rule) -> bool:
    """Rewrite ``mode="ratchet"`` to ``mode="block"`` in the rule's own ``Rule(...)`` call. False if not found."""
    path = root / rule.source
    if not rule.source or not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    names = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Rule"):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        rule_id, mode = keywords.get("id"), keywords.get("mode")
        resolved = rule_id.value if isinstance(rule_id, ast.Constant) else None
        if isinstance(rule_id, ast.Name):
            resolved = names.get(rule_id.id)
        if resolved != rule.id or not (isinstance(mode, ast.Constant) and mode.value == "ratchet"):
            continue
        lines = text.splitlines(keepends=True)
        line = lines[mode.lineno - 1].encode("utf-8")
        assert mode.end_col_offset is not None
        lines[mode.lineno - 1] = (line[: mode.col_offset] + b'"block"' + line[mode.end_col_offset :]).decode("utf-8")
        path.write_text("".join(lines), encoding="utf-8")
        return True
    return False


def write_baseline(path: Path, counts: Counts, rules: dict[str, Rule]) -> None:
    payload = {
        "_comment": (
            "Shrink-only rule baseline (scripts/af_rules.py). Per rule, per key (usually a file): today's count. "
            "Counts only go down: run `make rules-update` after fixing violations. Never raise a count by hand."
        ),
        "rules": {
            rule_id: dict(sorted(counts.get(rule_id, {}).items()))
            for rule_id in sorted(rules)
            if rules[rule_id].mode == "ratchet"
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------------------- ratchet judgement


def waiver_credit(rule_id: str, baseline: Counts, current: Counts, key: str) -> int:
    """How far the base rule dropped below its baseline in ``key``: the room a ``-waived`` count gains.

    Turning an existing violation into a reasoned waiver keeps (base + waived) constant and passes; a new waiver on
    new code raises the sum and fails.
    """
    if not rule_id.endswith(WAIVED_SUFFIX):
        return 0
    base_id = rule_id.removesuffix(WAIVED_SUFFIX)
    return max(0, baseline.get(base_id, {}).get(key, 0) - current.get(base_id, {}).get(key, 0))


def _drop(rule_id: str, rules: dict[str, Rule], baseline: Counts, current: Counts, path: str) -> int:
    """How far ``rule_id`` fell below its baseline in ``path``, less what that file spent on its own waivers."""
    drop = max(0, baseline.get(rule_id, {}).get(path, 0) - current.get(rule_id, {}).get(path, 0))
    waived_id = rule_id + WAIVED_SUFFIX
    if waived_id in rules:
        waived_rise = current.get(waived_id, {}).get(path, 0) - baseline.get(waived_id, {}).get(path, 0)
        drop -= min(drop, max(0, waived_rise))
    return drop


def move_credit(
    rules: dict[str, Rule], selected: list[Rule], baseline: Counts, current: Counts, branch: BranchFiles
) -> Counts:
    """Per rule, the extra count each new file may hold: the rule's drop in the branch's other files, handed to the
    new files in path order. Their combined credit never exceeds that drop, so the repo total for the rule cannot
    rise. Only per-file ratchets take part."""
    credit: Counts = {}
    for rule in selected:
        if rule.mode != "ratchet" or rule.metric is not None or not rule.per_file:
            continue
        new = sorted(path for path in branch.new if rule.scope.matches(path))
        other = [path for path in branch.other if rule.scope.matches(path)]
        pool = sum(_drop(rule.id, rules, baseline, current, path) for path in other)
        for path in new:
            if pool <= 0:
                break
            excess = current.get(rule.id, {}).get(path, 0) - baseline.get(rule.id, {}).get(path, 0)
            granted = min(pool, max(0, excess))
            if granted:
                credit.setdefault(rule.id, {})[path] = granted
                pool -= granted
    return credit


def allowed(rule: Rule, baseline: Counts, key: str, current: Counts | None = None, moved: Counts | None = None) -> int:
    if rule.mode == "block":
        return rule.metric or 0
    value = baseline.get(rule.id, {}).get(key, 0)
    if rule.metric is not None:
        return max(value, rule.metric)
    extra = (moved or {}).get(rule.id, {}).get(key, 0)
    return value + waiver_credit(rule.id, baseline, current or {}, key) + extra


def regressions(
    current: Counts, baseline: Counts, selected: list[Rule], moved: Counts | None = None
) -> list[tuple[Rule, str, int, int]]:
    found = []
    for rule in selected:
        if rule.mode == "external":
            continue
        for key, value in sorted(current.get(rule.id, {}).items()):
            limit = allowed(rule, baseline, key, current, moved)
            if value > limit:
                found.append((rule, key, value, limit))
    return found


def stale_entries(current: Counts, baseline: Counts, selected: list[Rule]) -> list[tuple[Rule, str, int, int]]:
    """Baselined keys of ``stale="error"`` ratchets whose count fell: ``(rule, key, now, recorded)``."""
    found = []
    for rule in selected:
        if rule.mode != "ratchet" or rule.stale != "error":
            continue
        for key, recorded in sorted(baseline.get(rule.id, {}).items()):
            now = current.get(rule.id, {}).get(key, 0)
            if now < recorded:
                found.append((rule, key, now, recorded))
    return found


def unrecorded_moves(current: Counts, baseline: Counts, selected: list[Rule], moved: Counts) -> list:
    """New files whose count passes only on move credit: the baseline must record it before the branch merges."""
    found = []
    for rule in selected:
        for path in sorted(moved.get(rule.id, {})):
            value = current.get(rule.id, {}).get(path, 0)
            recorded = baseline.get(rule.id, {}).get(path, 0)
            if value > recorded:
                found.append((rule, path, value, recorded))
    return found


def updated_baseline(
    rules: dict[str, Rule], baseline: Counts, current: Counts, moved: Counts, *, seed: bool = True
) -> tuple[Counts, int, list[str]]:
    """Lower every count to today's; record waiver conversions and moves; seed rules the baseline has never seen.

    Returns (new baseline, entries changed, rules seeded). Nothing else can raise a count.
    """
    changed = 0
    updated: Counts = {}
    for rule_id, entries in baseline.items():
        rule = rules.get(rule_id)
        if rule is None or rule.mode != "ratchet":
            changed += len(entries)  # a deleted or re-moded rule leaves the baseline
            continue
        updated[rule_id] = {}
        for key, value in entries.items():
            now = current.get(rule_id, {}).get(key, 0)
            if rule.metric is not None and now <= rule.metric:
                now = 0
            kept = min(value, now)
            changed += value != kept
            if kept:
                updated[rule_id][key] = kept
    for rule_id in rules:
        if not rule_id.endswith(WAIVED_SUFFIX) or rule_id not in baseline:
            continue
        for key, now in current.get(rule_id, {}).items():
            old = baseline.get(rule_id, {}).get(key, 0)
            kept = min(now, old + waiver_credit(rule_id, baseline, current, key))
            if kept > old:
                updated.setdefault(rule_id, {})[key] = kept
                changed += 1
    for rule_id, entries in moved.items():
        for key, extra in entries.items():
            old = updated.get(rule_id, {}).get(key, 0)
            kept = min(current.get(rule_id, {}).get(key, 0), baseline.get(rule_id, {}).get(key, 0) + extra)
            if kept > old:
                updated.setdefault(rule_id, {})[key] = kept
                changed += 1
    seeded = []
    if seed:
        for rule_id, rule in sorted(rules.items()):
            if rule.mode == "ratchet" and rule_id not in baseline:
                entries = {
                    key: value
                    for key, value in current.get(rule_id, {}).items()
                    if rule.metric is None or value > rule.metric
                }
                updated[rule_id] = entries
                seeded.append(rule_id)
                changed += len(entries)
    return updated, changed, seeded
