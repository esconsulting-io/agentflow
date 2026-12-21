"""Deprecated entry point for the ERR-1 error-envelope gate.

The checks are rules `ERR-1/detail-code-dict` (ratchet) and `ERR-1/error-code-header-read` (block) in
rules/err_1_detail_code_dict.py; counts are in verification/rules_baseline.json. Run them with `make rules`;
`make rules-update` lowers the counts after fixes (the old `--update`).
"""

from __future__ import annotations

import sys

from rules.engine import cli

RULE_IDS = ("ERR-1/detail-code-dict", "ERR-1/error-code-header-read")

if __name__ == "__main__":
    if "--update" in sys.argv[1:]:
        sys.exit(cli.main(["--update"]))
    sys.exit(cli.legacy_gate(RULE_IDS, description="ERR-1 error envelope"))
