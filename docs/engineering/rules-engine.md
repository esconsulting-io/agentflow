# Rules engine

AgentFlow's code rules are enforced by one runner, `scripts/af_rules.py` (`make rules`), against one shrink-only
baseline, `verification/rules_baseline.json`. Each rule is one file in `rules/`. Adding or tightening a rule is one
file and one PR: see [adding-a-rule.md](adding-a-rule.md). The generated catalog of every rule, with examples, is
[rules.md](rules.md).

## Why

Before the engine, checks lived in five places with five waiver formats and five update commands: the ruff `select`
list, `scripts/check_ratchet.py` and its baseline, about ten `scripts/check_*.py` gates with their own baselines, the
pyright baseline, and contract tests. Adding a rule meant knowing which place to touch. Now there is one place to
declare a rule, one command to run them, one baseline format, one waiver syntax and one CI job.

## A rule file

`rules/<slug>.py` declares `RULE = Rule(...)` (or `RULES = [...]` for a family that shares one detector pass):

```python
RULE = Rule(
    id="ERR-4/exception-text",  # <rulebook ID>/<slug>; the rulebook ID is the anchor
    title="raw exception text in an HTTP response",
    detector=AstGrep({"pattern": "HTTPException($$$, detail=str($E), $$$)"}, message="detail=str($E)"),
    mode="block",  # block (the default and the target) | ratchet (scaffolding while violations remain) | external
    scope=PRODUCTION,  # include/exclude globs; owner exemptions are excludes
    fix="Return a fixed public message and log the exception with its traceback.",
    example="agentflow_core/app/api_errors.py:58",  # a good example in the tree
    rationale="Exception text leaks internals (SQL, paths, secrets) across the trust boundary.",
)
```

Fields: `id`, `title`, `detector`, `mode`, `scope`, `fix`, `example`, `rationale`, and optionally `metric` (a ratchet
over a measured value such as module length), `waivers` (`counted` or `none`), `waiver_cases`, `waiver_tag` and `fixtures`.
The engine loads every `rules/*.py` whose name does not start with `_`; `rules/_ast.py` holds shared AST helpers and
`rules/engine/` is the runner.

## Detector kinds

| Kind | Use it for | Runs |
|---|---|---|
| `Ruff("S608", config=...)` | anything ruff already detects | one batched `ruff check --select` over all ruff rules |
| `AstGrep({...}, message=...)` | structural patterns: a call shape, an argument, a construct inside another | in-process via `ast-grep-py`, per file |
| `Visitor(check)` | logic a pattern cannot express (counts, owners, cross-node facts in one file) | per file; `check(file)` yields `(line, message)` |
| `Script(run)` | whole-repo facts: import graphs, ORM metadata, migrations, registries | once per run; findings may key on non-files (`table.column`, a module) |
| `External(job, command)` | dynamic checks that need their own CI job (cold imports, load budgets) | not in `make rules`; `--rule ID` runs `command`; `--explain` documents it |

The engine parses each file once and shares the tree (`file.of(ast.Call)` indexes nodes by type); large runs spread
across CPUs in spawned workers, never forked ones, so a threaded caller (pytest with ddtrace) cannot deadlock them.
The whole tree takes a few seconds.

**Pattern engine: ast-grep.** Rules should be readable by whoever reviews them. An ast-grep pattern is written in
Python syntax with metavariables (`HTTPException($$$, detail=str($E))`), supports relational rules (`inside`, `has`,
`not`, `any`, `all`) for the cases that need context, and runs in-process from a pinned wheel (`ast-grep-py`, Rust,
no binary to install, no network, no telemetry). Semgrep would do the same job but is heavier, slower to start, and
its license and telemetry make it a worse default for an open-source dev dependency. Regexes are too fragile for code
and raw `ast` visitors are verbose for simple shapes, so `Visitor` stays for the cases that need logic.

## Modes

- **block** (the default): no violation allowed. Nothing is baselined. A rule is done when it is here.
- **ratchet**: `verification/rules_baseline.json` holds today's count per rule per key (usually a file). A key may stay
  at or below its count; a key without an entry may have none. Fixing never fails; `make rules-update` then lowers the
  count to lock the gain in. A ratchet with `stale="error"` (import contracts, where each entry is one allowed edge) fails
  instead while a baselined count is above today's, until `make rules-update` records the drop, so the room a fix
  freed cannot be spent on a new violation. A **metric** ratchet (module size) holds a value per key and allows `max(baseline,
  limit)`.
- **external**: runs as its own CI job. The engine lists and explains it; `af_rules.py --rule ID` runs its command.

A ratchet is temporary scaffolding, not a resting state. A rule lands as a ratchet only when the code already has
violations: it starts at today's count, new code cannot add to it and every fix is locked in. When the count and its
uncased waivers both reach 0, `make rules-update` rewrites `mode="ratchet"` to `mode="block"` in the rule file and drops
its baseline entries, and `tests/unit/rules/test_engine.py::test_no_ratchet_rule_sits_at_zero` fails if a ratchet is
left at 0. `python scripts/af_rules.py --debt` lists what is left per rule: violations, uncased waivers (debt) and
cased waivers (allowed, not debt).

## One baseline

```json
{"rules": {"QRY-5/S608-waived": {"agentflow_core/app/endpoints/usage.py": 3}, "DATA-1/closed-vocabulary": {"agents.icon_type": 1}}}
```

Per rule, per key: a count. The key is a file for per-file rules and whatever the rule names for `Script` rules
(`table.column`, a module in an import cycle). Rules not in the file are new: `make rules-update` seeds them with
today's count, which is how a new ratchet lands. Nothing else raises a count except these two moves, which `--update`
records and which cannot raise the repo total:

- **Waiver credit.** A rule's `-waived` count may rise by as much as its base count fell in the same file, so turning
  a counted violation into a reasoned waiver passes, and a new waiver on new code fails.
- **Move credit.** A file this branch adds (or renames into place) may hold a rule's violations up to the amount that
  rule fell in the other files this branch changes, so splitting a module or breaking a cycle passes. Credit comes only
  from drops in this diff, never from stale headroom. Main has no diff to credit after the merge, so a branch that
  relies on move credit fails until `--update` has written the moved counts into the baseline (the
  unrecorded-credit check from #2882 and #2920).

`--regenerate` rewrites the baseline from scratch and is owner-only. Never hand-edit the file (#2916).

## One waiver syntax

A waiver silences one site and must say why that site is safe:

- Ruff-backed rules keep ruff's form plus the rule tag: `# noqa: S608  # QRY-5: column comes from the fixed map`. A
  `noqa` without the tag still counts as a violation.
- Every other rule: `# allow[ERR-4/exception-text]: message is the validated enum name` on the line, or on a comment
  line directly above it. Without a reason it does not waive. The migration linter's
  `# migration-lint: allow MIG-4/timeout <reason>` is read as the same thing.

A waiver is debt unless the rule declares the case. A rule lists its legitimate exceptions in
`waiver_cases={"cli-banner": "the CLI entry point prints its own banner"}`, and a waiver that names one is allowed:
`# allow[TEST-9/no-print:cli-banner]: <why>`, or `# noqa: S608  # QRY-5[fixed-columns]: <why>` for ruff rules. Cased
waivers are reported (`<id>-allowed`, shown by `--debt`), never baselined and never debt.

An uncased waiver is debt. On a ratchet with `waivers="counted"` (the default) it is counted in the shrink-only
`<id>-waived` twin, so existing waivers do not break the build but cannot multiply; on a block rule it is a violation
whose message lists the rule's allowed cases. `waivers="none"` accepts no waiver at all.

## Fixtures are the examples

`rules/fixtures/<slug>/bad/*.py` must trigger the rule on exactly the lines marked `# expect: RULE-ID`;
`good/*.py` must not trigger it. A fixture's first line may be `# path: agentflow_core/x.py` to check it as if it lived
there (scopes and owner exemptions depend on the path). `tests/unit/rules/test_rule_fixtures.py` runs them all, and
every per-file rule must have both. `--explain` and [rules.md](rules.md) print the same files, and a test fails when
`rules.md` is stale, so the examples people read are the ones the detector is tested against.

## Running it

```bash
make rules                                   # every rule of the `rules` job
make rules ARGS="--paths agentflow_core/services" # one area
make rules-update                            # after fixes, or to seed a new rule
make rules-explain ID=QRY-5                  # what, why, how to fix, examples
make new-rule ID=ERR-9/short-name            # scaffold a rule and its fixtures
make rules-test                              # the engine and every fixture
python scripts/af_rules.py --report --rule LAYER-1 --paths framework
python scripts/af_rules.py --list
```

Output is `file:line RULE-ID message`, grouped by rule with the fix, a good example and the `--explain` command. In
GitHub Actions each new violation is also an annotation on the diff. Pre-commit runs `af_rules.py`; Claude Code runs
`af_rules.py --hook` on every edited file (per-file rules only).

## What runs where

- CI job `rules` runs every rule except `external` ones. It is the single check to make required on `main`.
- `external` rules keep their own jobs because they import or execute the application: `cold-imports` (one 16-core job),
  `checkout-budget` (load profile), and `typecheck` (pyright). They are listed as rules so `--explain` and the
  catalog cover them.
- Old entry points (`scripts/check_ratchet.py` and the other `scripts/check_*.py` gates) stay as thin wrappers until
  nothing calls them.
