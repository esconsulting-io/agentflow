"""Build a preview of Core from any commit, for experiments (docs/releasing.md, section 2.1).

A preview is versioned `<pyproject version>.dev<run>+g<sha>`. The `+g<sha>` local version means PyPI rejects it and
it sorts below every real release of the same base, so a preview can never be published or picked by accident.
It creates no tag and no release; the workflow keeps it as a CI artifact that expires.

Its manifest records the migrations the commit adds that are not on the release branch. A preview with such
migrations must never run against a shared database: it would leave the schema at a revision no release can
upgrade from. Consumers' deploy checks read `off_release_branch_migrations` to refuse that.

    python scripts/release/build_preview.py --commit <sha> --run <n> --release-branch origin/main --output dist/preview
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tomllib

from scripts.build_alpha import REPOSITORY, build_wheel, resolve_commit

MIGRATIONS = "agentflow_core/migrations/versions"


def preview_version(base: str, run: int, sha: str) -> str:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", base):
        raise ValueError(f"pyproject.toml must hold a plain base version, not {base!r}")
    if run < 1 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("A preview needs a positive run number and a full commit SHA")
    return f"{base}.dev{run}+g{sha[:12]}"


def off_branch_migrations(source_sha: str, release_branch: str) -> list[str]:
    """Migration files the commit adds that are not on the release branch."""
    merge_base = subprocess.check_output(
        ["git", "merge-base", source_sha, release_branch], cwd=REPOSITORY, text=True
    ).strip()
    added = subprocess.check_output(
        [
            "git",
            "diff",
            "--name-only",
            "--diff-filter=A",
            merge_base,
            source_sha,
            "--",
            MIGRATIONS,
            "migrations/versions",
        ],
        cwd=REPOSITORY,
        text=True,
    ).split()
    return sorted(path for path in added if path.endswith(".py"))


def write_preview_manifest(
    output: Path, *, version: str, source_sha: str, release_branch: str, migrations: list[str]
) -> dict:
    wheels = list(output.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one core wheel")
    files = [wheels[0], output / "core-requirements.txt"]
    manifest = {
        "schema_version": 1,
        "channel": "preview",
        "repository": "esconsulting-io/agentflow",
        "version": version,
        "source_sha": source_sha,
        "release_branch": release_branch,
        "off_release_branch_migrations": migrations,
        "shared_database_safe": not migrations,
        "files": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files},
    }
    (output / "core-release.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--run", type=int, required=True, help="CI run number, so previews of one commit differ")
    parser.add_argument("--release-branch", required=True, help="ref releases are cut from, e.g. origin/main")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    source_sha = resolve_commit(args.commit)
    pyproject = subprocess.check_output(["git", "show", f"{source_sha}:pyproject.toml"], cwd=REPOSITORY, text=True)
    base = tomllib.loads(pyproject)["project"]["version"]
    version = preview_version(base, args.run, source_sha)
    build_wheel(version, base=base, source_sha=source_sha, output=args.output)
    migrations = off_branch_migrations(source_sha, args.release_branch)
    manifest = write_preview_manifest(
        args.output.resolve(),
        version=version,
        source_sha=source_sha,
        release_branch=args.release_branch,
        migrations=migrations,
    )
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
