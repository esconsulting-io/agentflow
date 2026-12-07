"""Deprecated entry point for the NEUT-1 customer-name gate.

The check is rule `NEUT-1/customer-names` in rules/neut_1_customer_names.py; its per-file counts are in
verification/rules_baseline.json and the reviewed reasons in that rule file. Run it with `make rules`.

    python scripts/check_customer_names.py              # the gate
    python scripts/check_customer_names.py --report     # current counts per file
    python scripts/check_customer_names.py --hash NAME  # denylist entry for a new name
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine import cli  # noqa: E402 - the repo root must be importable first
from rules.neut_1_customer_names import name_hash  # noqa: E402

RULE_ID = "NEUT-1/customer-names"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", action="store_true", help="print current counts")
    parser.add_argument("--hash", metavar="NAME", help="print the denylist line for NAME and exit")
    args = parser.parse_args(argv)
    if args.hash:
        print(f"{name_hash(args.hash)} {len(args.hash.strip())}")
        return 0
    return cli.main(["--rule", RULE_ID, *(["--report"] if args.report else [])])


if __name__ == "__main__":
    sys.exit(main())
