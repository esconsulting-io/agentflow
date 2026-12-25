# Adding a rule

One file, its examples, one baseline update, one PR. Design background: [rules-engine.md](rules-engine.md).

## 1. Scaffold

```bash
make new-rule ID=QRY-4/offset-pagination
```

This creates `rules/qry_4_offset_pagination.py` and `rules/fixtures/qry_4_offset_pagination/{bad,good}/example.py`.
The ID is `<rulebook ID>/<short-name>`; the rulebook ID ties it to the rulebook section it enforces.

## 2. Write the detector

Pick the simplest kind that can express the rule:

- ruff already has it: `Ruff("S608")`;
- it is a shape in the code: `AstGrep({...})` (patterns are Python with `$NAME` / `$$$` metavariables; try them in
  the [ast-grep playground](https://ast-grep.github.io/playground.html) with language Python);
- it needs logic over one file: `Visitor(check)`;
- it needs the whole repo (import graph, ORM metadata): `Script(run)`.

Worked example — keyset pagination instead of OFFSET (rulebook QRY-4):

```python
"""QRY-4/offset-pagination: list queries page with OFFSET, so each page costs more as history grows."""

from __future__ import annotations

from rules.engine.api import AstGrep, Rule

RULE = Rule(
    id="QRY-4/offset-pagination",
    title="OFFSET pagination",
    detector=AstGrep({"pattern": "$QUERY.offset($N)"}, message=".offset($N)"),
    mode="ratchet",
    fix=(
        "Page by a keyset: filter on the last row's sort key (`WHERE (created_at, id) < (:after_ts, :after_id)`), "
        "order by the same key and `LIMIT :page_size`; return the last key as the next cursor."
    ),
    example="agentflow_core/database/conversation_store.py:210",
    rationale="OFFSET makes the database read and discard every earlier row, so page N costs O(N) and grows forever.",
)
```

- `scope` defaults to production code (`PRODUCTION`). Exempt the module that legitimately owns the construct with
  `scope=PRODUCTION.but(exclude=["agentflow_core/x/owner.py"])` rather than with a waiver.
- `mode="block"` is the default and the target. Use `mode="ratchet"` only while the code still has violations: it
  freezes today's count, and `make rules-update` flips the rule back to block when the count reaches 0.
- If some sites are legitimately exempt, declare the cases: `waiver_cases={"case-slug": "when it applies"}`. Prefer a
  scope exclude when the exemption is a whole module.
- `fix` is what the author should write instead, concretely; `example` points at a good site in the tree.

## 3. Write the examples

`bad/` files mark every line the rule must report; `good/` files must report nothing:

```python
# rules/fixtures/qry_4_offset_pagination/bad/offset.py
def page(query, number: int, size: int):
    return query.limit(size).offset(number * size)  # expect: QRY-4/offset-pagination
```

```python
# rules/fixtures/qry_4_offset_pagination/good/keyset.py
def page(query, model, after_id: int | None, size: int):
    if after_id is not None:
        query = query.where(model.id < after_id)
    return query.order_by(model.id.desc()).limit(size)
```

Start a fixture with `# path: agentflow_core/x/owner.py` to check it as if it lived there (for scope exemptions). Several
bad and good files are fine; include the near-misses the rule must not flag.

## 4. Test, seed, document

```bash
make rules-test                                       # your fixtures, plus every other rule's
make rules-update                                     # seeds QRY-4/offset-pagination with today's count
python scripts/af_rules.py --write-docs               # regenerates docs/engineering/rules.md
make rules-explain ID=QRY-4                           # check what authors will see
```

`make rules-update` prints `Seeded QRY-4/offset-pagination: N in M.` From now on that count can only go down. Commit
the rule file, the fixtures, `verification/rules_baseline.json` and `docs/engineering/rules.md` in one PR, and say the
seeded count in the PR body.

## 5. After it lands

- A violation prints as `file:line RULE-ID message` with the fix and example, in CI (`rules` job), pre-commit and the
  Claude Code hook.
- A site that really is fine names a case the rule declares: `# allow[QRY-4/offset-pagination:<case>]: <why>` (ruff
  rules: `# noqa: CODE  # TAG[<case>]: <why>`). A waiver without a declared case is debt: counted and shrink-only on a
  ratchet, a violation on a block rule. If the site is fine but no case fits, add the case to the rule in review.
- Whoever fixes violations runs `make rules-update` to lock the lower count in; at 0 it flips the rule to block.
- `python scripts/af_rules.py --debt` shows what is left per rule.

## Changing or removing a rule

- Tightening a detector so it finds more sites: give the stricter check a new ID (seeded by `make rules-update`) and
  delete the old rule in the same PR, so the baseline is never raised by hand.
- Removing a rule: delete its file and fixtures; `make rules-update` drops its baseline entry.
- Never raise a count by hand. If a count must rise (a reviewed exception), that is an owner's `--regenerate`, stated
  in the PR body.
