"""Write or check `release-history/legacy-releases.json`, the releases Core published before it moved repository.

Core moved to a repository with a clean history. The releases cut before the move stay, immutable and downloadable, in
the archived legacy repository; their tags do not exist in the new one. The ledger is the committed record of them:
`next_version.py` counts its entries as released (numbers are never reused and the next cut continues above the last
legacy release), and `rehearse.py` downloads ledger baselines from the legacy repository and checks every asset against
the digest recorded here.

The ledger is generated read-only from the legacy repository's published releases and tags, never typed:

    python scripts/release/legacy_ledger.py write --source esconsulting-io/agentflow     # before the move
    python scripts/release/legacy_ledger.py check --source esconsulting-io/agentflow-legacy

`--source` is where the releases are read from; the ledger always records `LEGACY_REPOSITORY`, the archive's name
after the move. `check` exits non-zero when the ledger and the source disagree. Needs an authenticated `gh` and a
checkout whose `--main-ref` (default `origin/main`) is this repository's `main`.

Each entry's `main_commit` is the oldest commit on `main` whose tree is byte-identical to the release's tree, or null.
Most legacy release commits are not in this repository (the history was scrubbed), but the scrubbed `main` holds an
identical snapshot of each, so tools that read a release's files (MIG-6 reads the latest stable's schema) use that.
"""

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "release-history" / "legacy-releases.json"
LEGACY_REPOSITORY = "esconsulting-io/agentflow-legacy"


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


def build(releases: list[dict], commits: dict[str, str], trees: dict[str, str], main_by_tree: dict[str, str]) -> dict:
    """The ledger document for the published (non-draft) releases, oldest first by publication time."""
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
                "commit": commits[tag],
                "main_commit": main_by_tree.get(trees[commits[tag]]),
                "published_at": release["published_at"],
                "prerelease": release["prerelease"],
                "immutable": release.get("immutable", False),
                "assets": dict(sorted(assets.items())),
            }
        )
    entries.sort(key=lambda entry: (entry["published_at"], entry["tag"]))
    return {"repository": LEGACY_REPOSITORY, "releases": entries}


def render(ledger: dict) -> str:
    return json.dumps(ledger, indent=2) + "\n"


def read_source(source: str, main_ref: str) -> dict:
    commits = tag_commits(source)
    return build(
        _gh_json(f"repos/{source}/releases?per_page=100"),
        commits,
        release_trees(source, commits),
        main_commits_by_tree(main_ref),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("write", "check"))
    parser.add_argument("--source", required=True, help="owner/name to read the legacy releases from")
    parser.add_argument("--ledger", type=Path, default=LEDGER)
    parser.add_argument("--main-ref", default="origin/main", help="this repository's main, for main_commit")
    args = parser.parse_args(argv)
    expected = render(read_source(args.source, args.main_ref))
    if args.command == "write":
        args.ledger.parent.mkdir(parents=True, exist_ok=True)
        args.ledger.write_text(expected)
        print(f"wrote {len(json.loads(expected)['releases'])} releases to {args.ledger}")
        return 0
    if not args.ledger.exists() or args.ledger.read_text() != expected:
        print(f"{args.ledger} does not match the releases in {args.source}; rerun with write", file=sys.stderr)
        return 1
    print(f"{args.ledger} matches {args.source}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
