"""Write or check `release-history/legacy-releases.json`, the releases Core published in earlier repositories.

Core has moved repository twice. Releases can't move between repositories, so the ones cut before each move stay,
immutable and downloadable, where they were published, and their tags do not exist in this one:

- `esconsulting-io/agentflow-legacy`: everything up to `v0.18.0rc2`, including every stable before the first move.
- `esconsulting-io/agentflow-interim`: the releases cut between the first and the second move. Until the second move
  this is the repository named `esconsulting-io/agentflow` (the same repository ID, renamed by the move).

The ledger is the committed record of them, and each entry names the repository its release lives in.
`next_version.py` counts its entries as released (numbers are never reused and the next cut continues above the last
recorded release), and `rehearse.py` downloads a ledger baseline from the entry's repository and checks every asset
against the digest recorded here.

The ledger is generated read-only from the source repositories' published releases and tags, never typed. Each
`--source` is `READ` or `READ=RECORDED`: the releases are read from `READ` and recorded as living in `RECORDED`
(default `READ`), which lets the ledger name a repository by the name it will have after a rename:

    # before the second move: the interim releases are still under the current name
    python scripts/release/legacy_ledger.py write --source esconsulting-io/agentflow-legacy \
        --source esconsulting-io/agentflow=esconsulting-io/agentflow-interim
    # after it
    python scripts/release/legacy_ledger.py check --source esconsulting-io/agentflow-legacy \
        --source esconsulting-io/agentflow-interim

Never read the interim releases from `esconsulting-io/agentflow` after the second move: that name is then the new
repository, whose releases are not legacy. A tag published in two sources is refused. `check` exits non-zero when the
ledger and the sources disagree. Needs an authenticated `gh` that reads every source and a checkout whose `--main-ref`
(default `origin/main`) is this repository's `main`.

Each entry's `main_commit` is the oldest commit on `main` whose tree is byte-identical to the release's tree, or null.
Most legacy release commits are not in this repository (the history was scrubbed), but the scrubbed `main` holds an
identical snapshot of each, so tools that read a release's files (MIG-6 reads the latest stable's schema) use that.
"""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "release-history" / "legacy-releases.json"
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _gh_json(*args: str) -> list[dict]:
    output = subprocess.check_output(["gh", "api", "--paginate", "--slurp", *args], text=True)
    return [item for page in json.loads(output) for item in page]


def tag_commits(source: str) -> dict[str, str]:
    """Tag name -> the commit it points at (annotated tags peeled)."""
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{source}.git", "refs/tags/v*"], text=True
    )
    commits: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in output.splitlines():
        sha, ref = line.split("\t")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            peeled[name.removesuffix("^{}")] = sha
        else:
            commits[name] = sha
    return commits | peeled


def release_trees(source: str, commits: dict[str, str]) -> dict[str, str]:
    """Commit -> tree for each release commit, read from the source repository's API (the objects need not be local)."""
    return {
        commit: subprocess.check_output(
            ["gh", "api", f"repos/{source}/git/commits/{commit}", "--jq", ".tree.sha"], text=True
        ).strip()
        for commit in sorted(set(commits.values()))
    }


def main_commits_by_tree(main_ref: str) -> dict[str, str]:
    """Tree -> the oldest commit on `main_ref` with that tree."""
    log = subprocess.check_output(["git", "log", "--reverse", "--format=%H %T", main_ref], cwd=ROOT, text=True)
    oldest: dict[str, str] = {}
    for line in log.splitlines():
        commit, tree = line.split()
        oldest.setdefault(tree, commit)
    return oldest


def parse_source(value: str) -> tuple[str, str]:
    """`READ` or `READ=RECORDED` -> (read from, recorded as)."""
    read, _, recorded = value.partition("=")
    recorded = recorded or read
    for name in (read, recorded):
        if not _REPOSITORY.fullmatch(name):
            raise argparse.ArgumentTypeError(f"{name!r} is not an owner/name repository")
    return read, recorded


def build(
    releases: list[dict],
    commits: dict[str, str],
    trees: dict[str, str],
    main_by_tree: dict[str, str],
    *,
    repository: str,
) -> list[dict]:
    """The ledger entries for one source's published (non-draft) releases, recorded as living in `repository`."""
    entries = []
    for release in releases:
        if release["draft"]:
            continue
        tag = release["tag_name"]
        if tag not in commits:
            raise ValueError(f"{tag} is published but its tag is missing")
        assets = {}
        for asset in release["assets"]:
            digest = asset.get("digest") or ""
            if not digest.startswith("sha256:"):
                raise ValueError(f"{tag}/{asset['name']} has no sha256 digest")
            assets[asset["name"]] = digest.removeprefix("sha256:")
        entries.append(
            {
                "tag": tag,
                "repository": repository,
                "commit": commits[tag],
                "main_commit": main_by_tree.get(trees[commits[tag]]),
                "published_at": release["published_at"],
                "prerelease": release["prerelease"],
                "immutable": release.get("immutable", False),
                "assets": dict(sorted(assets.items())),
            }
        )
    return entries


def ledger(entries: list[dict]) -> dict:
    """The ledger document: every source's entries, oldest first by publication time; a tag appears once."""
    seen: dict[str, str] = {}
    for entry in entries:
        if entry["tag"] in seen:
            raise ValueError(f"{entry['tag']} is published in both {seen[entry['tag']]} and {entry['repository']}")
        seen[entry["tag"]] = entry["repository"]
    return {"releases": sorted(entries, key=lambda entry: (entry["published_at"], entry["tag"]))}


def render(ledger: dict) -> str:
    return json.dumps(ledger, indent=2) + "\n"


def read_sources(sources: list[tuple[str, str]], main_ref: str) -> dict:
    main_by_tree = main_commits_by_tree(main_ref)
    entries = []
    for read, recorded in sources:
        commits = tag_commits(read)
        entries += build(
            _gh_json(f"repos/{read}/releases?per_page=100"),
            commits,
            release_trees(read, commits),
            main_by_tree,
            repository=recorded,
        )
    return ledger(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("write", "check"))
    parser.add_argument(
        "--source",
        required=True,
        action="append",
        type=parse_source,
        help="READ or READ=RECORDED: read releases from READ, record them as living in RECORDED (repeatable)",
    )
    parser.add_argument("--ledger", type=Path, default=LEDGER)
    parser.add_argument("--main-ref", default="origin/main", help="this repository's main, for main_commit")
    args = parser.parse_args(argv)
    expected = render(read_sources(args.source, args.main_ref))
    if args.command == "write":
        args.ledger.parent.mkdir(parents=True, exist_ok=True)
        args.ledger.write_text(expected)
        print(f"wrote {len(json.loads(expected)['releases'])} releases to {args.ledger}")
        return 0
    if not args.ledger.exists() or args.ledger.read_text() != expected:
        names = ", ".join(read for read, _ in args.source)
        print(f"{args.ledger} does not match the releases in {names}; rerun with write", file=sys.stderr)
        return 1
    print(f"{args.ledger} matches {', '.join(read for read, _ in args.source)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
