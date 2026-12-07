"""Deprecated entry point: the code-quality ratchet now runs under the rules engine (``scripts/af_rules.py``).

Every rule this script used to define is a file in ``rules/`` and its counts live in
``verification/rules_baseline.json``. This wrapper keeps the old command lines working until nothing calls them:

    python scripts/check_ratchet.py                  -> python scripts/af_rules.py --rule <the ratchet rules>
    python scripts/check_ratchet.py --update         -> python scripts/af_rules.py --update
    python scripts/check_ratchet.py --report --rule QRY-5/S608 --paths framework/services
    python scripts/check_ratchet.py --hook           -> python scripts/af_rules.py --hook

Use ``make rules`` / ``make rules-update`` / ``python scripts/af_rules.py --explain <ID>`` instead.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine import cli  # noqa: E402 - the repo root must be importable first

# The rules this script owned before the engine; a bare run checks exactly these.
LEGACY_RULES = (
    "QRY-5/S608",
    "ORG-1/C901",
    "ORG-1/function-length",
    "ORG-1/module-size",
    "LAYER-1/PLC0415",
    "ASYNC-1/ASYNC",
    "ASYNC-3/create-task",
    "CFG-1/env-access",
    "STRM-1/streaming-response",
    "DATA-6/table",
    "ERR-2/error-frame",
    "CONN-2/redis-incr",
    "CONN-2/redis-eval",
    "CONN-2/redis-client",
    "CONN-3/http-client",
    "ASYNC-1/asyncio-run",
    "OBS-1/log-and-reraise",
    "OBS-2/warning-event",
    "OBS-2/stdlib-logger",
    "CFG-1/settings-module-import",
    "ERR-5/broad-catch-4xx",
    "ERR-5/broad-catch-no-traceback",
    "ERR-1/HTTPException",
)


def translate(argv: list[str]) -> list[str]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--paths", nargs="*")
    parser.add_argument("--rule", action="append")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--regenerate", action="store_true")
    parser.add_argument("--hook", action="store_true")
    args = parser.parse_args(argv)
    out: list[str] = []
    if args.update or args.regenerate:
        return ["--update" if args.update else "--regenerate"]
    if args.hook:
        out.append("--hook")
    if args.report:
        out.append("--report")
    if args.paths:
        out += ["--paths", *args.paths]
    for rule_id in args.rule or LEGACY_RULES:
        out += ["--rule", rule_id]
    return out


def main(argv: list[str] | None = None) -> int:
    return cli.main(translate(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
