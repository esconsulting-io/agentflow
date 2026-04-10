#!/usr/bin/env python3
"""Fail on high-risk stale documentation patterns.

This catches known drift points between docs and current code/contracts.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PatternCheck:
    label: str
    pattern: re.Pattern[str]
    files: tuple[Path, ...]


@dataclass(frozen=True)
class RequiredCheck:
    label: str
    pattern: re.Pattern[str]
    file: Path


def iter_files(root: Path) -> tuple[Path, ...]:
    files: list[Path] = []
    files.extend((root / ".cursor" / "rules").glob("*.mdc"))
    files.extend((root / "docs").glob("**/*.mdx"))
    files.extend((root / "README.md", root / "AGENTS.md", root / "CLAUDE.md"))
    return tuple(p for p in files if p.is_file())


def find_line_numbers(text: str, pattern: re.Pattern[str]) -> list[int]:
    lines: list[int] = []
    for match in pattern.finditer(text):
        line_no = text.count("\n", 0, match.start()) + 1
        lines.append(line_no)
    return lines


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    candidate_files = iter_files(root)

    checks = [
        PatternCheck(
            label="obsolete tool decorator import path",
            pattern=re.compile(r"framework\.tools\.decorators"),
            files=candidate_files,
        ),
        PatternCheck(
            label="obsolete @sub_agent parameter name",
            pattern=re.compile(r"\bmaster_agents\b"),
            files=candidate_files,
        ),
        PatternCheck(
            label="removed execution endpoint",
            pattern=re.compile(r"/agent/\{agent_id\}/execute"),
            files=candidate_files,
        ),
        PatternCheck(
            label="incorrect capabilities route prefix",
            pattern=re.compile(r"/agent/\{agent_id\}/capabilities/\*"),
            files=candidate_files,
        ),
        PatternCheck(
            label="obsolete memory endpoints",
            pattern=re.compile(r"^(GET|PATCH|DELETE) /memory\\s*$", re.MULTILINE),
            files=tuple((root / "docs").glob("**/*.mdx")),
        ),
        PatternCheck(
            label="obsolete formatter command",
            pattern=re.compile(r"black \. --line-length 88"),
            files=candidate_files,
        ),
        PatternCheck(
            label="stale CI Python version claim",
            pattern=re.compile(r"Python: 3\.12 in CI/Docker"),
            files=(root / "AGENTS.md", root / "CLAUDE.md"),
        ),
        PatternCheck(
            label="invalid rules symlink path mention",
            pattern=re.compile(r"\.Codex/rules"),
            files=(root / "AGENTS.md",),
        ),
        PatternCheck(
            label="non-existent SDK API",
            pattern=re.compile(r"Tool\.list_all\("),
            files=tuple((root / "docs").glob("**/*.mdx")),
        ),
    ]

    required_checks = [
        RequiredCheck(
            label="AGENTS Python runtime statement",
            pattern=re.compile(r"\*\*Python\*\*: 3\.11 in CI/Docker\. 3\.11\+ minimum local\."),
            file=root / "AGENTS.md",
        ),
        RequiredCheck(
            label="CLAUDE Python runtime statement",
            pattern=re.compile(r"\*\*Python\*\*: 3\.11 in CI/Docker\. 3\.11\+ minimum local\."),
            file=root / "CLAUDE.md",
        ),
    ]

    failures = 0

    for check in checks:
        for file_path in check.files:
            text = file_path.read_text(encoding="utf-8")
            for line in find_line_numbers(text, check.pattern):
                rel = file_path.relative_to(root)
                print(f"FAIL [{check.label}] {rel}:{line}")
                failures += 1

    for required in required_checks:
        text = required.file.read_text(encoding="utf-8")
        if not required.pattern.search(text):
            rel = required.file.relative_to(root)
            print(f"FAIL [missing required text: {required.label}] {rel}")
            failures += 1

    if failures:
        print(f"\nDocumentation consistency checks failed ({failures} issue(s)).")
        return 1

    print("Documentation consistency checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
