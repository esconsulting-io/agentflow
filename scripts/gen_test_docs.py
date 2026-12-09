"""Generate the marker and directory tables in tests/README.md and the tests/ tree in the testing rule (TEST-1).

Sources: the pytest markers registered in ``pyproject.toml``, the blocking-CI selection in ``scripts/run_ci_tests.sh``
and ``scripts/ci_test_sharding.py``, and the directories under ``tests/`` (described in
``rules/test_1_test_docs.py``). The rule ``TEST-1/test-docs`` (``make rules``, CI lint) fails when a generated
block is stale or a test doc names a marker, path or make target that does not exist.

    python scripts/gen_test_docs.py          # rewrite the generated blocks
    python scripts/gen_test_docs.py --check  # fail when they are out of date
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rules.test_1_test_docs import (  # noqa: E402 - the repo root must be importable first
    problems,
    regenerate,
    render_blocks,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if a test doc is stale or names something missing")
    args = parser.parse_args(argv)
    if not args.check:
        for path, blocks in render_blocks(ROOT).items():
            target = ROOT / path
            text = target.read_text(encoding="utf-8")
            fresh = regenerate(text, blocks)
            if fresh != text:
                target.write_text(fresh, encoding="utf-8")
                print(f"wrote {path}")
    found = list(problems(ROOT))
    for path, line, message in found:
        print(f"{path}:{line} TEST-1/test-docs {message}")
    if found:
        return 1
    print("Test docs are up to date.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
