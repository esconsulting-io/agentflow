"""Decide in the `test` check whether ci.yml's test jobs had to run, from what each of them uploaded.

The unit job and every integration shard decide on their own whether a change needs tests. A job that ran them uploads
`ci-test-reports-<job>`; a job that found nothing to test uploads `ci-test-skipped-<job>`, written by `skip`. Nothing
needed testing only if every job said so about the same two commits. Runs in an interpreter without the project.
"""

import argparse
import json
from pathlib import Path
import sys

REPORTS = "ci-test-reports-"
SKIPPED = "ci-test-skipped-"
RECORD = "decision.json"


def skip(directory: Path, *, base: str, head: str, shards: int | None) -> None:
    """Record that this job found nothing to test. An integration shard also says how many shards there are."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / RECORD).write_text(json.dumps({"base": base, "head": head, "shards": shards}))


def tests_needed(artifacts: Path, *, head: str) -> bool:
    """True when the jobs ran tests, or left nothing at all, which the report checks reject."""
    names = sorted(path.name for path in artifacts.iterdir()) if artifacts.is_dir() else []
    ran = [name.removeprefix(REPORTS) for name in names if name.startswith(REPORTS)]
    skipped = [name.removeprefix(SKIPPED) for name in names if name.startswith(SKIPPED)]
    if not skipped:
        return True
    if ran:
        raise ValueError(f"The test jobs disagree: {', '.join(ran)} ran tests, {', '.join(skipped)} found no change")
    records = {name: json.loads((artifacts / f"{SKIPPED}{name}" / RECORD).read_text()) for name in skipped}
    shards = max((record["shards"] for record in records.values() if record["shards"] is not None), default=1)
    expected = {"unit", *(f"integration-{shard}" for shard in range(1, shards + 1))}
    if missing := sorted(expected - set(skipped)):
        raise ValueError(f"No report and no decision from {', '.join(missing)}")
    compared = sorted({(record["base"], record["head"]) for record in records.values()})
    if len(compared) != 1 or not compared[0][0] or compared[0][1] != head:
        raise ValueError(f"The test jobs did not all compare {head} with the same commit: {compared}")
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    skip_parser = commands.add_parser("skip", help="record that this job found nothing to test")
    skip_parser.add_argument("directory", type=Path)
    skip_parser.add_argument("--base", required=True)
    skip_parser.add_argument("--head", required=True)
    skip_parser.add_argument("--shards", type=int, help="the number of integration shards, from a shard")
    needed_parser = commands.add_parser("needed", help="print code=true or code=false for $GITHUB_OUTPUT")
    needed_parser.add_argument("artifacts", type=Path)
    needed_parser.add_argument("--head", required=True)
    options = parser.parse_args()
    if options.command == "skip":
        skip(options.directory, base=options.base, head=options.head, shards=options.shards)
    else:
        try:
            print(f"code={str(tests_needed(options.artifacts, head=options.head)).lower()}")
        except (OSError, KeyError, ValueError) as error:
            sys.exit(f"::error::{error}")
