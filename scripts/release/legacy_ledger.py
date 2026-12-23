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
after the move. `check` exits non-zero when the ledger and the source disagree. Needs an authenticated `gh`.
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


def build(releases: list[dict], commits: dict[str, str]) -> dict:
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


def read_source(source: str) -> dict:
    return build(_gh_json(f"repos/{source}/releases?per_page=100"), tag_commits(source))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("write", "check"))
    parser.add_argument("--source", required=True, help="owner/name to read the legacy releases from")
    parser.add_argument("--ledger", type=Path, default=LEDGER)
    args = parser.parse_args(argv)
    expected = render(read_source(args.source))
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
