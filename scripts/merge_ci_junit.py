"""Merge per-shard pytest JUnit reports into the stable CI report path."""

from __future__ import annotations

import argparse
import copy
from pathlib import Path
import xml.etree.ElementTree as ET

COUNT_ATTRIBUTES = ("tests", "failures", "errors", "skipped")


def _suite_elements(root: ET.Element) -> list[ET.Element]:
    if root.tag == "testsuite":
        return [root]
    return list(root.findall("testsuite"))


def merge_junit_reports(*, input_paths: list[Path], output_path: Path) -> None:
    if not input_paths:
        raise ValueError("at least one JUnit input report is required")

    totals = dict.fromkeys(COUNT_ATTRIBUTES, 0)
    duration = 0.0
    merged_root = ET.Element("testsuites", name="agentflow-ci-shards")

    for input_path in input_paths:
        source_root = ET.parse(input_path).getroot()
        suites = _suite_elements(source_root)
        if not suites:
            raise ValueError(f"JUnit report contains no test suites: {input_path}")

        for suite in suites:
            merged_suite = copy.deepcopy(suite)
            suite_name = merged_suite.attrib.get("name", "pytest")
            merged_suite.set("name", f"{input_path.parent.name}/{suite_name}")
            for attribute in COUNT_ATTRIBUTES:
                totals[attribute] += int(merged_suite.attrib.get(attribute, "0"))
            duration += float(merged_suite.attrib.get("time", "0"))
            merged_root.append(merged_suite)

    merged_root.attrib.update({attribute: str(value) for attribute, value in totals.items()})
    merged_root.set("time", f"{duration:.6f}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(merged_root).write(output_path, encoding="utf-8", xml_declaration=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("inputs", nargs="+", type=Path)
    args = parser.parse_args()
    merge_junit_reports(input_paths=args.inputs, output_path=args.output)


if __name__ == "__main__":
    main()
