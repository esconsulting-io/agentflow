"""Fail a pull request from a fork when a commit lacks its author's DCO sign-off.

The sign-off is the ``Signed-off-by: Name <email>`` trailer that ``git commit -s`` adds. It certifies the Developer
Certificate of Origin (https://developercertificate.org). Merge commits need none.

Usage: python scripts/check_dco.py [--base origin/main] [--head HEAD]
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

_EMAIL = re.compile(r"<([^<>\s]+)>\s*$")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, errors="replace").stdout


def unsigned_commits(root: Path, base: str, head: str) -> list[str]:
    """The commits in ``base..head`` with no sign-off from their author's email, as ``<sha> <subject> (<email>)``."""
    unsigned = []
    for commit in _git(root, "rev-list", "--reverse", "--no-merges", f"{base}..{head}").split():
        author, subject = _git(root, "log", "-1", "--format=%ae%n%s", commit).rstrip("\n").split("\n", 1)
        trailers = _git(root, "log", "-1", "--format=%(trailers:key=Signed-off-by,valueonly)", commit).splitlines()
        signers = {match[1].lower() for line in trailers if (match := _EMAIL.search(line))}
        if author.lower() not in signers:
            unsigned.append(f"{commit[:10]} {subject} ({author})")
    return unsigned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)
    unsigned = unsigned_commits(Path.cwd(), args.base, args.head)
    if unsigned:
        print("These commits have no Signed-off-by line matching their author's email:")
        print(*(f"  {commit}" for commit in unsigned), sep="\n")
        print(
            "\nSigning off certifies the Developer Certificate of Origin (https://developercertificate.org). "
            "To sign every commit on your branch:\n"
            "  git rebase --signoff <the branch your pull request targets>\n"
            "  git push --force-with-lease\n"
            "Use `git commit -s` for new commits. See the License section of CONTRIBUTING.md."
        )
        return 1
    print("Every commit is signed off.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
