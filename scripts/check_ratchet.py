"""Shrink-only code-quality ratchet: per-rule, per-file violation counts may only go down.

Each rule counts violations per file in production code. ``verification/ratchet_baseline.json``
records today's counts. A file may stay at or below its count; a file without an entry may have
none. Fixing violations never fails the check; ``--update`` then lowers the baseline to lock the
gain in. Nothing but ``--regenerate`` (owner-only, run just before merging a baseline change) can
raise a count.

    python scripts/check_ratchet.py                      # check the whole tree (CI, pre-commit)
    python scripts/check_ratchet.py --report             # current counts per rule and directory
    python scripts/check_ratchet.py --rule QRY-5/S608 --paths framework/services
    python scripts/check_ratchet.py --update             # lower counts after fixes (never raises)
    python scripts/check_ratchet.py --hook               # Claude Code PostToolUse hook (stdin JSON)
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = _ROOT / "verification" / "ratchet_baseline.json"

# Production code only. Tests, migrations, scripts, benchmarks and examples are out of scope.
SCOPE = (
    "agents",
    "app",
    "artifacts",
    "config",
    "connection_providers",
    "content_packs",
    "framework",
    "tools",
    "main.py",
)
_SKIP_PARTS = frozenset({"__pycache__", ".venv", "node_modules", "tests"})

MAX_COMPLEXITY = 25
MAX_FUNCTION_LINES = 150
MAX_MODULE_LINES = 2000

# CFG-1: the only places allowed to read process environment.
_ENV_ACCESS_ALLOWED = ("config/", "framework/tenant_discovery.py")

# ORG-1/module-size: the ORM schema mirror grows with every table, column and index the migrations add, and the
# schema-drift gate requires it to declare them all, so its size is not a design smell to ratchet.
_MODULE_SIZE_EXEMPT = frozenset({"framework/database/migration_models.py"})


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    fix: str
    example: str
    ruff_select: str | None = None
    # A metric rule baselines one number per file (e.g. module length) instead of a violation count.
    metric: bool = False


RULES: dict[str, Rule] = {
    rule.id: rule
    for rule in (
        Rule(
            "QRY-5/S608",
            "SQL text built from runtime values",
            "Make every runtime value a bind parameter (text(...) with :name params). Interpolate identifiers "
            "only from a closed allowlist checked at the site. A true false positive (module constant) gets "
            "`# noqa: S608  # QRY-5: <reason>`.",
            "framework/knowledge/vectordb/pgvector_db.py:135",
            ruff_select="S608",
        ),
        Rule(
            "ORG-1/C901",
            f"function cyclomatic complexity over {MAX_COMPLEXITY}",
            "Split the function into named helpers (one decision per helper) until complexity is at most "
            f"{MAX_COMPLEXITY}. Behaviour-preserving; add a characterization test first if none covers it.",
            "framework/tenant_discovery.py:130",
            ruff_select="C901",
        ),
        Rule(
            "ORG-1/function-length",
            f"function longer than {MAX_FUNCTION_LINES} lines",
            f"Extract cohesive steps into named helpers until the function is at most {MAX_FUNCTION_LINES} lines.",
            "framework/tenant_discovery.py:130",
        ),
        Rule(
            "ORG-1/module-size",
            f"module longer than {MAX_MODULE_LINES} lines",
            f"A module over {MAX_MODULE_LINES} lines may only shrink. Move a cohesive group of functions or "
            "classes into a sibling module instead of adding to this one.",
            "framework/knowledge/internals/concurrency.py:1",
            metric=True,
        ),
        Rule(
            "LAYER-1/PLC0415",
            "import inside a function",
            "Move the import to module top. Type-only use goes under `if TYPE_CHECKING:`. A cycle inside your "
            "area is restructured. A cycle crossing areas, or a deliberate lazy import of a heavy optional "
            "dependency, keeps `# noqa: PLC0415  # LAYER-1: <reason>`.",
            "framework/agents/identity.py:1",
            ruff_select="PLC0415",
        ),
        Rule(
            "ASYNC-1/ASYNC",
            "blocking call in async code",
            "Keep the event loop free: `await asyncio.to_thread(...)` for blocking file/SDK work, async clients "
            "for network I/O, `asyncio.sleep` instead of `time.sleep`.",
            "framework/knowledge/upload_staging.py:440",
            ruff_select="ASYNC",
        ),
        Rule(
            "ASYNC-3/create-task",
            "unowned asyncio task",
            "Detached work goes through `fire_and_forget(coro, description=...)` "
            "(framework.utils.async_tasks); sibling lifetimes use `asyncio.TaskGroup`; otherwise keep and await "
            "the task.",
            "framework/llm/litellm_service.py:1616",
        ),
        Rule(
            "CFG-1/env-access",
            "process environment read outside config/",
            'Declare a typed, described `Field(..., alias="ENV_NAME")` in config/ and read it through the '
            "`settings` instance. Tenant scope goes through framework.tenant_discovery.resolve_tenants().",
            "config/tenant_database.py:38",
        ),
        Rule(
            "ERR-1/HTTPException",
            "new HTTPException (gate only; converting existing sites is deferred)",
            "Do not add HTTPException. Raise `ApiError(status_code, code, message, details)` from "
            "app.api_errors. Existing sites stay until the error-code registry lands.",
            "app/api_errors.py:58",
        ),
    )
}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str


# --------------------------------------------------------------------------------------------- files


def _in_scope(relative: str) -> bool:
    parts = relative.split("/")
    return relative.endswith(".py") and parts[0] in SCOPE and not _SKIP_PARTS.intersection(parts)


def scoped_files(paths: list[str] | None = None) -> list[str]:
    if paths:
        result = []
        for raw in paths:
            path = (_ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
            try:
                relative = path.relative_to(_ROOT).as_posix()
            except ValueError:
                continue
            if path.is_dir():
                result.extend(
                    p.relative_to(_ROOT).as_posix()
                    for p in sorted(path.rglob("*.py"))
                    if _in_scope(p.relative_to(_ROOT).as_posix())
                )
            elif path.is_file() and _in_scope(relative):
                result.append(relative)
        return sorted(set(result))
    result = []
    for top in SCOPE:
        target = _ROOT / top
        if target.is_file():
            result.append(top)
        elif target.is_dir():
            result.extend(p.relative_to(_ROOT).as_posix() for p in sorted(target.rglob("*.py")))
    return [path for path in result if _in_scope(path)]


# ---------------------------------------------------------------------------------------------- ruff


def _ruff_command() -> list[str] | None:
    explicit = os.environ.get("RUFF")
    if explicit:
        return [explicit]
    venv_ruff = _ROOT / ".venv" / "bin" / "ruff"
    if venv_ruff.exists():
        return [str(venv_ruff)]
    found = shutil.which("ruff")
    if found:
        return [found]
    try:
        import ruff  # noqa: F401, PLC0415 - optional: only to learn whether `python -m ruff` works

        return [sys.executable, "-m", "ruff"]
    except ImportError:
        return None


def ruff_violations(files: list[str], rules: list[Rule]) -> list[Violation]:
    selected = {rule.ruff_select: rule for rule in rules if rule.ruff_select}
    if not selected or not files:
        return []
    command = _ruff_command()
    if command is None:
        raise SystemExit("ruff is not installed; run `uv sync` or set RUFF=/path/to/ruff")
    result = subprocess.run(
        [
            *command,
            "check",
            "--no-fix",
            "--exit-zero",
            "--output-format=json",
            "--select",
            ",".join(selected),
            "--config",
            f"lint.mccabe.max-complexity={MAX_COMPLEXITY}",
            *files,
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"ruff failed ({result.returncode}):\n{result.stderr}")
    violations = []
    for item in json.loads(result.stdout or "[]"):
        code = item["code"] or ""
        rule = selected.get(code) or next((r for prefix, r in selected.items() if code.startswith(prefix)), None)
        if rule is None:
            continue
        relative = Path(item["filename"]).resolve().relative_to(_ROOT).as_posix()
        violations.append(Violation(rule.id, relative, item["location"]["row"], f"{code} {item['message']}"))
    return violations


# ----------------------------------------------------------------------------------------------- AST


def _is_os_attr(node: ast.AST, names: frozenset[str]) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr in names
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


_ENV_NAMES = frozenset({"environ", "getenv", "environb", "getenvb", "putenv", "unsetenv"})
_TASK_FACTORIES = frozenset({"create_task", "ensure_future"})


def _task_receiver_is_unowned(func: ast.Attribute) -> bool:
    receiver = func.value
    if isinstance(receiver, ast.Name):
        return receiver.id == "asyncio" or "loop" in receiver.id.lower()
    if isinstance(receiver, ast.Call):  # asyncio.get_running_loop().create_task(...)
        inner = receiver.func
        name = inner.attr if isinstance(inner, ast.Attribute) else getattr(inner, "id", "")
        return "loop" in name
    if isinstance(receiver, ast.Attribute):
        return "loop" in receiver.attr.lower()
    return False


def ast_violations(relative: str, source: str, rules: list[Rule]) -> list[Violation]:
    wanted = {rule.id for rule in rules}
    violations: list[Violation] = []
    lines = source.count("\n") + (0 if source.endswith("\n") or not source else 1)
    if "ORG-1/module-size" in wanted and lines > MAX_MODULE_LINES and relative not in _MODULE_SIZE_EXEMPT:
        violations.append(Violation("ORG-1/module-size", relative, 1, f"module has {lines} lines"))
    try:
        tree = ast.parse(source, filename=relative)
    except SyntaxError as exc:
        return [*violations, Violation("syntax", relative, exc.lineno or 1, f"cannot parse: {exc.msg}")]

    check_env = "CFG-1/env-access" in wanted and not relative.startswith(_ENV_ACCESS_ALLOWED)
    os_imported_names: set[str] = set()
    if check_env:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                os_imported_names.update(alias.asname or alias.name for alias in node.names if alias.name in _ENV_NAMES)

    for node in ast.walk(tree):
        if "ORG-1/function-length" in wanted and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            if length > MAX_FUNCTION_LINES:
                violations.append(
                    Violation("ORG-1/function-length", relative, node.lineno, f"{node.name}() is {length} lines")
                )
        if check_env:
            if _is_os_attr(node, _ENV_NAMES):
                violations.append(Violation("CFG-1/env-access", relative, node.lineno, f"os.{node.attr}"))
            elif isinstance(node, ast.Name) and node.id in os_imported_names and isinstance(node.ctx, ast.Load):
                violations.append(Violation("CFG-1/env-access", relative, node.lineno, f"{node.id} (from os)"))
        if isinstance(node, ast.Call):
            func = node.func
            if "ERR-1/HTTPException" in wanted:
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if name == "HTTPException":
                    violations.append(Violation("ERR-1/HTTPException", relative, node.lineno, "HTTPException(...)"))
            if (
                "ASYNC-3/create-task" in wanted
                and isinstance(func, ast.Attribute)
                and func.attr in _TASK_FACTORIES
                and _task_receiver_is_unowned(func)
            ):
                violations.append(
                    Violation(
                        "ASYNC-3/create-task", relative, node.lineno, f"{ast.unparse(func)}(...) without an owner"
                    )
                )
    return violations


def collect(files: list[str], rules: list[Rule]) -> list[Violation]:
    violations = ruff_violations(files, rules)
    ast_rules = [rule for rule in rules if not rule.ruff_select]
    if ast_rules:
        # File opens dominate on slow volumes, so overlap them; parsing stays on this thread.
        with ThreadPoolExecutor(max_workers=16) as pool:
            sources = pool.map(lambda relative: (_ROOT / relative).read_text(encoding="utf-8"), files)
            for relative, source in zip(files, sources, strict=True):
                violations.extend(ast_violations(relative, source, ast_rules))
    return violations


def measure(violations: list[Violation]) -> dict[str, dict[str, int]]:
    """Per rule, per file: the violation count, or the measured value for metric rules."""
    counts: dict[str, dict[str, int]] = defaultdict(dict)
    for violation in violations:
        rule = RULES.get(violation.rule)
        if rule is not None and rule.metric:
            counts[rule.id][violation.path] = int(violation.message.split()[2])
    for (rule_id, path), count in Counter(
        (v.rule, v.path) for v in violations if v.rule in RULES and not RULES[v.rule].metric
    ).items():
        counts[rule_id][path] = count
    return counts


# ------------------------------------------------------------------------------------------ baseline


def load_baseline() -> dict[str, dict[str, int]]:
    if not BASELINE_PATH.exists():
        return {}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["rules"]


def write_baseline(rules: dict[str, dict[str, int]]) -> None:
    payload = {
        "_comment": (
            "Shrink-only code-quality ratchet (scripts/check_ratchet.py). Counts may only go down: run "
            "`python scripts/check_ratchet.py --update` after fixing violations. Never raise a count by hand."
        ),
        "limits": {
            "max_complexity": MAX_COMPLEXITY,
            "max_function_lines": MAX_FUNCTION_LINES,
            "max_module_lines": MAX_MODULE_LINES,
        },
        "rules": {rule_id: dict(sorted(rules.get(rule_id, {}).items())) for rule_id in RULES},
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def allowed(rule: Rule, baseline: dict[str, dict[str, int]], path: str) -> int:
    value = baseline.get(rule.id, {}).get(path, 0)
    if rule.metric:
        return max(value, MAX_MODULE_LINES)
    return value


# ------------------------------------------------------------------------------------------- git aid


def _changed_lines() -> dict[str, set[int]]:
    """Lines added since the merge base with origin/main, so new violations can be pointed at."""
    try:
        base = subprocess.run(
            ["git", "merge-base", "HEAD", os.environ.get("RATCHET_BASE_REF", "origin/main")],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        diff = subprocess.run(
            ["git", "diff", "-U0", "--no-color", base, "--", *SCOPE],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {}
    changed: dict[str, set[int]] = defaultdict(set)
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and current:
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if match:
                start, length = int(match.group(1)), int(match.group(2) or 1)
                changed[current].update(range(start, start + length))
    return changed


# ---------------------------------------------------------------------------------------------- main


def _regressions(
    current: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]], rules: list[Rule], files: list[str]
) -> list[tuple[Rule, str, int, int]]:
    found = []
    for rule in rules:
        for path in files:
            value = current.get(rule.id, {}).get(path, 0)
            limit = allowed(rule, baseline, path)
            if value > limit:
                found.append((rule, path, value, limit))
    return found


def _render(regressions, violations: list[Violation], github: bool) -> str:
    by_key: dict[tuple[str, str], list[Violation]] = defaultdict(list)
    for violation in violations:
        by_key[(violation.rule, violation.path)].append(violation)
    changed = _changed_lines()
    out = []
    for rule, path, value, limit in regressions:
        if rule.metric:
            out.append(
                f"[{rule.id}] {path}: {value} lines, limit {limit}. {rule.title}.\n"
                f"  Fix: {rule.fix}\n  Good example: {rule.example}"
            )
            if github:
                out.append(f"::error file={path},line=1,title={rule.id}::{value} lines > limit {limit}. {rule.fix}")
            continue
        out.append(
            f"[{rule.id}] {path}: {value} violation(s), baseline allows {limit}. "
            f"Remove {value - limit}. {rule.title}.\n"
            f"  Fix: {rule.fix}\n  Good example: {rule.example}"
        )
        for violation in sorted(by_key[(rule.id, path)], key=lambda v: v.line):
            new = " <- changed on this branch" if violation.line in changed.get(path, ()) else ""
            out.append(f"    {path}:{violation.line}: {violation.message}{new}")
            if github and (new or not changed):
                out.append(
                    f"::error file={path},line={violation.line},title={rule.id}::{violation.message}. {rule.fix}"
                )
    return "\n".join(out)


def _report(current: dict[str, dict[str, int]], rules: list[Rule]) -> None:
    for rule in rules:
        per_file = current.get(rule.id, {})
        if rule.metric:
            print(f"{rule.id}: {len(per_file)} files over {MAX_MODULE_LINES} lines")
        else:
            print(f"{rule.id}: {sum(per_file.values())} in {len(per_file)} files")
        per_dir: Counter[str] = Counter()
        for path, value in per_file.items():
            per_dir["/".join(path.split("/")[:2])] += 1 if rule.metric else value
        for directory, value in per_dir.most_common():
            print(f"    {directory}: {value}")


def _hook_files() -> list[str]:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return []
    tool_input = payload.get("tool_input") or {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    return [path] if path else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--paths", nargs="*", help="limit the check to these files or directories")
    parser.add_argument("--rule", action="append", choices=sorted(RULES), help="limit to one or more rules")
    parser.add_argument("--report", action="store_true", help="print current counts and exit 0")
    parser.add_argument("--update", action="store_true", help="lower baseline counts to current (never raises)")
    parser.add_argument("--regenerate", action="store_true", help="rewrite the baseline from scratch (owner only)")
    parser.add_argument(
        "--hook", action="store_true", help="Claude Code PostToolUse hook: read the edited file from stdin"
    )
    args = parser.parse_args(argv)

    rules = [RULES[rule_id] for rule_id in (args.rule or RULES)]
    if args.hook:
        files = scoped_files(_hook_files())
        if not files:
            return 0
    else:
        files = scoped_files(args.paths)
    full_tree = not args.paths and not args.hook

    violations = collect(files, rules)
    syntax = [v for v in violations if v.rule == "syntax"]
    if syntax and not args.hook:
        for violation in syntax:
            print(f"{violation.path}:{violation.line}: {violation.message}", file=sys.stderr)
        return 1
    current = measure(violations)

    if args.report:
        _report(current, rules)
        return 0

    if args.regenerate:
        if not full_tree or args.rule:
            parser.error("--regenerate runs on the whole tree and every rule")
        write_baseline(current)
        print(f"Wrote {BASELINE_PATH.relative_to(_ROOT)}")
        return 0

    baseline = load_baseline()
    regressions = _regressions(current, baseline, rules, files)

    if args.update:
        if not full_tree or args.rule:
            parser.error("--update runs on the whole tree and every rule")
        lowered = 0
        updated: dict[str, dict[str, int]] = {}
        for rule_id, entries in baseline.items():
            updated[rule_id] = {}
            for path, value in entries.items():
                now = current.get(rule_id, {}).get(path, 0)
                if RULES[rule_id].metric and now <= MAX_MODULE_LINES:
                    now = 0
                kept = min(value, now)
                lowered += value != kept
                if kept:
                    updated[rule_id][path] = kept
        write_baseline(updated)
        print(f"Lowered {lowered} baseline entries.")
        if regressions:
            print("Not raised (fix these instead):", file=sys.stderr)
            print(_render(regressions, violations, github=False), file=sys.stderr)
            return 1
        return 0

    if regressions:
        stream = sys.stderr if args.hook else sys.stdout
        print(
            "Code-quality ratchet: these files gained violations. Fix them; never raise "
            "verification/ratchet_baseline.json by hand. Rules: rulebook ORG-1, QRY-5, LAYER-1, ASYNC-1, "
            "ASYNC-3, CFG-1, ERR-1.\n",
            file=stream,
        )
        print(_render(regressions, violations, github=bool(os.environ.get("GITHUB_ACTIONS"))), file=stream)
        return 2 if args.hook else 1

    if full_tree:
        shrinkable = sum(
            1
            for rule_id, entries in baseline.items()
            for path, value in entries.items()
            if current.get(rule_id, {}).get(path, 0) < value
        )
        if shrinkable:
            print(
                f"Ratchet OK. {shrinkable} baseline entries can shrink: run `python scripts/check_ratchet.py --update`."
            )
        else:
            print("Ratchet OK.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
