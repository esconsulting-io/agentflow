"""Record each partition's actual pytest selection and verify all partitions before combining their reports.

Hosted CI runs each integration shard on its own machine. Local preflight runs partitions one after another.
"""

import argparse
import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET


def pytest_collection_finish(session):
    # xdist verifies identical collections across workers. Its controller has no items.
    if not session.items or os.getenv("PYTEST_XDIST_WORKER", "gw0") != "gw0":
        return
    shard = os.environ["CI_TEST_SHARD"].upper()
    prefix = f"CI_{shard}_SHARD_"
    record = {
        "tier": shard,
        "index": int(os.environ[prefix + "INDEX"]),
        "total": int(os.environ[prefix + "TOTAL"]),
        "ids": [item.nodeid for item in session.items],
    }
    if shard == "SERIAL":
        # Imported here because the verifier runs in an interpreter without pytest.
        from scripts.ci_test_sharding import serial_plan_record

        record["plan"] = serial_plan_record(session.config)
    path = Path(os.environ["CI_REPORT_DIR"]) / "selection.json"
    path.write_text(json.dumps(record))


def verify(tier: str, directories: list[Path], *, coverage: bool = True) -> None:
    if not directories:
        raise ValueError(f"No {tier} partitions")
    seen = set()
    plan = None
    for index, directory in enumerate(directories):
        record = json.loads((directory / "selection.json").read_text())
        if (record["tier"], record["index"], record["total"]) != (tier, index, len(directories)):
            raise ValueError(f"Missing or duplicate partition at {directory}")
        # A shard skips the modules that its plan gives to another shard, so a test runs somewhere only if every
        # shard followed the same plan.
        if tier == "SERIAL":
            if index and record["plan"] != plan:
                raise ValueError(f"Different shard plan at {directory}")
            plan = record["plan"]
        ids = record["ids"]
        for nodeid in ids:
            if nodeid in seen:
                raise ValueError(f"Duplicate test in {directory}: {nodeid}")
            seen.add(nodeid)
        report = ET.parse(directory / "pytest-junit.xml")
        if not ids or len(report.findall(".//testcase")) < len(ids):
            raise ValueError(f"Incomplete JUnit report at {directory}")
        if coverage and not (directory / ".coverage").stat().st_size:
            raise ValueError(f"Empty coverage at {directory}")
    if plan and (missing := set(plan["split_ids"]) - seen):
        raise ValueError(f"{len(missing)} tests ran in no partition, such as {min(missing)}")
    print(f"{tier}: {len(seen)} tests, each in exactly one of {len(directories)} partitions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tier", choices=("SERIAL", "UNIT"))
    # "+", not "*": argparse would match "*" to nothing when an option stands between the tier and the directories.
    parser.add_argument("directories", nargs="+", type=Path)
    parser.add_argument("--no-coverage", action="store_true", help="the run collected no coverage (pushes to main)")
    arguments = parser.parse_args()
    verify(arguments.tier, arguments.directories, coverage=not arguments.no_coverage)
