"""Pick the next Core release number from the tags that already exist.

The number is never typed by a person: it is one more than the highest existing tag on the same base version,
and a commit that already has a release tag is refused, so one commit never ships under two numbers.
`pyproject.toml` holds the base version of the next release (for example 0.3.0); the release cut adds the suffix.

Usage (the release cut workflow runs this after `git fetch --tags`):

    python scripts/release/next_version.py --commit <sha> [--github-output "$GITHUB_OUTPUT"]
"""

import argparse
import json
from pathlib import Path
import re
import subprocess
import tomllib

ALPHA_TAG = re.compile(r"v(?P<base>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))a(?P<number>[1-9][0-9]*)")
RELEASE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:(?:a|rc)[1-9][0-9]*)?")
BASE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


class ReleaseRefused(ValueError):
    """The cut must not happen; the message says why."""


def base_version(pyproject_text: str) -> str:
    version = tomllib.loads(pyproject_text)["project"]["version"]
    if not BASE_VERSION.fullmatch(version):
        raise ReleaseRefused(
            f"pyproject.toml must hold the plain base version of the next release (like 0.3.0), not {version!r}"
        )
    return version


def next_alpha_tag(base: str, tags: list[str]) -> str:
    numbers = [int(match["number"]) for tag in tags if (match := ALPHA_TAG.fullmatch(tag)) and match["base"] == base]
    return f"v{base}a{max(numbers, default=0) + 1}"


def refuse_released_commit(commit: str, tags_at_commit: list[str]) -> None:
    released = sorted(tag for tag in tags_at_commit if RELEASE_TAG.fullmatch(tag))
    if released:
        raise ReleaseRefused(
            f"{commit} is already released as {', '.join(released)}; merge a change before cutting again"
        )


def _git(repository: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repository, text=True)


def plan(repository: Path, commit: str) -> dict[str, str]:
    sha = _git(repository, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    pyproject = _git(repository, "show", f"{sha}:pyproject.toml")
    base = base_version(pyproject)
    refuse_released_commit(sha, _git(repository, "tag", "--points-at", sha).split())
    tag = next_alpha_tag(base, _git(repository, "tag", "--list", "v*").split())
    return {"tag": tag, "version": tag[1:], "commit": sha, "base": base}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--github-output", type=Path, help="append key=value lines for GitHub Actions")
    args = parser.parse_args()
    try:
        result = plan(args.repository, args.commit)
    except ReleaseRefused as refusal:
        raise SystemExit(f"Release refused: {refusal}") from None
    print(json.dumps(result, indent=2))
    if args.github_output:
        with args.github_output.open("a") as output:
            output.writelines(f"{key}={value}\n" for key, value in result.items())


if __name__ == "__main__":
    main()
