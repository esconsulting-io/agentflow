"""Record the actual local pytest selection and verify it before combining reports."""

import json
import os
from pathlib import Path
import sys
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
    path = Path(os.environ["CI_REPORT_DIR"]) / "selection.json"
    path.write_text(json.dumps(record))


def verify(tier: str, directories: list[Path]) -> None:
    seen = set()
    for index, directory in enumerate(directories):
        record = json.loads((directory / "selection.json").read_text())
        if (record["tier"], record["index"], record["total"]) != (tier, index, len(directories)):
            raise ValueError(f"Missing or duplicate partition at {directory}")
        ids = record["ids"]
        for nodeid in ids:
            if nodeid in seen:
                raise ValueError(f"Duplicate test in {directory}: {nodeid}")
            seen.add(nodeid)
        report = ET.parse(directory / "pytest-junit.xml")
        if not ids or len(report.findall(".//testcase")) < len(ids):
            raise ValueError(f"Incomplete JUnit report at {directory}")
        if not (directory / ".coverage").stat().st_size:
            raise ValueError(f"Empty coverage at {directory}")


if __name__ == "__main__":
    verify(sys.argv[1], [Path(arg) for arg in sys.argv[2:]])
