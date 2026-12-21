"""Deprecated entry point for the schema conventions gate (rulebook DATA-1 to DATA-6).

The checks are the rules in rules/data_schema_conventions.py; their baselined `table.column` offenders live in
verification/rules_baseline.json. Run them with `make rules`, or
`python -m scripts.af_rules --rule DATA-1 --rule DATA-2 ...`; `make rules-update` drops fixed entries.
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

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
