#!/usr/bin/env python3
"""Check Core Concepts and Guides against the published HTTP contract."""

from __future__ import annotations

import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
METHOD_PATH = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/api/v1/[^\s`\"']+)")
RETIRED_NAMES = {
    "AGENTFLOW_ADMIN_SCOPES",
    "SLACK_DEFAULT_AGENT_REF",
    "SLACK_SOCKET_MODE_ENABLED",
    "SLACK_TENANT_ID",
}


def main() -> int:
    spec = json.loads((ROOT / "openapi.json").read_text())
    operations = {
        (method.upper(), path)
        for path, path_item in spec["paths"].items()
        for method in ("get", "post", "put", "patch", "delete")
        if method in path_item
    }
    findings: list[str] = []
    checked = 0

    for section in ("concepts", "guides"):
        for page in sorted((ROOT / section).rglob("*.mdx")):
            source = page.read_text()
            relative = page.relative_to(ROOT).as_posix()
            for match in METHOD_PATH.finditer(source):
                checked += 1
                method = match.group(1)
                path = match.group(2).split("?", 1)[0]
                if (method, path) not in operations:
                    line = source.count("\n", 0, match.start()) + 1
                    findings.append(f"{relative}:{line}: unpublished operation {method} {path}")
            for name in sorted(RETIRED_NAMES):
                for match in re.finditer(rf"\b{re.escape(name)}\b", source):
                    line = source.count("\n", 0, match.start()) + 1
                    findings.append(f"{relative}:{line}: retired configuration name {name}")

    print(f"checked {checked} Core Concepts and Guides HTTP operation references")
    for finding in findings:
        print(finding)
    print(f"findings: {len(findings)}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
