# Type checking

CI retains a zero-error global Pyright gate and strict package contracts in `pyright-contracts.json`.
The five promoted diagnostics also remain warnings globally so legacy packages can be migrated incrementally.
`verification/pyright_warning_baseline.json` records the existing warnings, not fixed behavior.

`scripts/check_pyright_baseline.py` compares the complete global JSON report with that exact inventory.
Each diagnostic includes its repository path, Pyright rule and message, lexical class/function owner,
and significant tokens of its logical source statement. Duplicate diagnostics retain their multiplicity.
Moving line numbers or changing insignificant whitespace does not change the anchor; a different failing
statement, owner, rule or message fails even when the total warning count is unchanged. Resolved diagnostics
also fail until removed from the baseline, preventing a removed defect from silently returning later.
No baseline permits an error, and malformed/incomplete reports fail.

Run the existing global analysis once, then check its report:

```bash
uv run pyright --outputjson > /tmp/agentflow-pyright.json || true
uv run python scripts/check_pyright_baseline.py /tmp/agentflow-pyright.json
uv run pyright --project pyright-contracts.json
```

After reviewing the exact diagnostics removed by a fix, regenerate the legacy inventory with the same report:

```bash
uv run python scripts/check_pyright_baseline.py /tmp/agentflow-pyright.json --write-baseline
```

Review that diff as code; adding an entry accepts a specific unresolved defect and is not a fix. New domain
packages and public extension contracts belong in the strict package gate. Broader legacy ORM and service
typing defects remain explicit work even while this enforcement ratchet passes.
