"""Fail a pull request that silently reverts a recent main commit it does not own.

A branch committed from a stale working tree can be rebased cleanly onto main and still delete everything a recent
main commit added: its diff simply contains those deletions. #2993 did that to #2972 (``write_scope``). This check
blames every line the PR deletes at the merge-base, groups the deletions by the main commit that added them, and fails
when the PR removes most of what a recent main commit added.

Lines the PR itself wrote are never counted (they are not on main), so a PR that moves or rewrites its own lines cannot
trip it, and editing a few lines of a recent commit stays well under the threshold.

Declared case: a deliberate revert. ``git revert`` commits ("This reverts commit <sha>.") are recognised, and any PR
commit may carry a trailer ``Revert-ok: <sha> <reason>`` naming the main commit it means to undo.

Usage: python scripts/check_stale_base_revert.py [--base origin/main] [--head HEAD]
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import sys

WINDOW = 50  # main commits before the merge-base that count as "recent"
THRESHOLD = 0.8  # share of a commit's surviving lines that counts as reverting it
MIN_LINES = 5  # ignore commits whose deleted share is this small in absolute terms

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+")
_REVERT_OK = re.compile(r"^Revert-ok:[ \t]*([0-9a-f]{7,40})[ \t]+\S", re.IGNORECASE | re.MULTILINE)
_GIT_REVERT = re.compile(r"This reverts commit ([0-9a-f]{7,40})")


@dataclass(frozen=True)
class Revert:
    commit: str
    subject: str
    removed: int
    surviving: int
    files: tuple[str, ...]


def _git(root: Path, *args: str) -> str:
    # Blame and show print file content, which may be binary; only commit ids and paths are read from the output.
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, errors="replace").stdout


def _removed_ranges(root: Path, base: str, head: str) -> dict[str, list[tuple[int, int]]]:
    """Per file, the (start, count) line ranges at ``base`` that the diff to ``head`` deletes."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in _git(root, "diff", "-U0", "--no-renames", "--no-color", base, head).splitlines():
        if line.startswith("--- "):
            current = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("@@") and current is not None:
            match = _HUNK.match(line)
            if match:
                start, count = int(match.group(1)), int(match.group(2) if match.group(2) is not None else "1")
                if count:
                    ranges.setdefault(current, []).append((start, count))
    return ranges


def _blame(root: Path, rev: str, path: str, ranges: list[tuple[int, int]] | None = None) -> Counter[str]:
    """Lines of ``path`` at ``rev`` (optionally only ``ranges``) counted by the commit that last added them."""
    args = ["blame", "--porcelain"]
    for start, count in ranges or []:
        args += ["-L", f"{start},+{count}"]
    try:
        out = _git(root, *args, rev, "--", path)
    except subprocess.CalledProcessError:
        return Counter()
    counts: Counter[str] = Counter()
    for line in out.splitlines():
        if re.match(r"^[0-9a-f]{40} \d+ \d+", line):
            counts[line[:40]] += 1
    return counts


def find_reverts(root: Path, base: str, head: str) -> list[Revert]:
    merge_base = _git(root, "merge-base", base, head).strip()
    own = set(_git(root, "rev-list", f"{merge_base}..{head}").split())
    messages = _git(root, "log", "--format=%B%x00", f"{merge_base}..{head}")
    declared = _REVERT_OK.findall(messages) + _GIT_REVERT.findall(messages)
    recent = set(_git(root, "rev-list", "--first-parent", f"--max-count={WINDOW}", merge_base).split())

    removed: Counter[str] = Counter()
    for path, ranges in _removed_ranges(root, merge_base, head).items():
        removed.update(_blame(root, merge_base, path, ranges))

    reverts = []
    for commit, count in removed.items():
        if commit not in recent or commit in own or count < MIN_LINES:
            continue
        if any(commit.startswith(sha) for sha in declared):
            continue
        files = tuple(_git(root, "show", "--format=", "--name-only", "--no-renames", commit).split())
        surviving = sum(_blame(root, merge_base, path)[commit] for path in files)
        if surviving and count / surviving >= THRESHOLD:
            subject = _git(root, "log", "-1", "--format=%s", commit).strip()
            reverts.append(Revert(commit, subject, count, surviving, files))
    return reverts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)
    root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    reverts = find_reverts(root, args.base, args.head)
    for revert in reverts:
        print(
            f"This PR deletes {revert.removed} of the {revert.surviving} lines that {revert.commit[:10]} "
            f'("{revert.subject}") added on main, in {", ".join(revert.files)}.'
        )
    if reverts:
        print(
            "\nThat is a silent revert, usually from committing a stale working tree. Restore those lines "
            "(rebase onto main and re-apply only your change). If the revert is intended, add a commit trailer "
            "`Revert-ok: <sha> <reason>` or use `git revert`."
        )
        return 1
    print("No stale-base revert.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
