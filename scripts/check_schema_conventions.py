"""Deprecated entry point for the schema conventions gate (rulebook DATA-1 to DATA-6).

The checks are the rules in rules/data_schema_conventions.py; their baselined `table.column` offenders live in
verification/rules_baseline.json. Run them with `make rules`, or
`python scripts/af_rules.py --rule DATA-1 --rule DATA-2 ...`; `make rules-update` drops fixed entries.
"""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine.cli import legacy_gate  # noqa: E402 - the repo root must be importable first

RULE_IDS = (
    "DATA-1/closed-vocabulary",
    "DATA-2/naive-timestamp",
    "DATA-3/plain-json",
    "DATA-4/tenant-identity",
    "DATA-5/fk-or-exempt",
    "DATA-5/lifecycle-flag",
    "DATA-6/float-money",
)

if __name__ == "__main__":
    sys.exit(legacy_gate(RULE_IDS, description="Schema conventions over Base.metadata (DATA-1 to DATA-6)"))
