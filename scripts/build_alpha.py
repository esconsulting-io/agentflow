"""Build a tagged core alpha from a clean Git archive without changing the checkout."""

import argparse
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import tomllib
from zipfile import ZipFile

REPOSITORY = Path(__file__).resolve().parents[1]


def alpha_version(tag: str) -> str:
    if not re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)a[1-9][0-9]*", tag):
        raise ValueError("Expected an alpha tag such as v0.3.0a1; use a new number for every candidate")
    return tag[1:]


def alpha_base(tag: str) -> str:
    return alpha_version(tag).split("a", 1)[0]


def verify_shared_head(source_sha: str) -> None:
    """Refuse publication of a feature, legacy, or superseded shared commit."""
    shared = json.loads(
        subprocess.check_output(["gh", "api", "repos/esconsulting-io/agentflow/git/ref/heads/alpha/shared"], text=True)
    )["object"]["sha"]
    if shared != source_sha:
        raise ValueError(f"Publish only the current alpha/shared head: expected {shared}, selected {source_sha}")


def write_release_manifest(output: Path, *, tag: str, source_sha: str, shared_head_sha: str | None = None) -> None:
    if shared_head_sha is not None and shared_head_sha != source_sha:
        raise ValueError("Shared alpha provenance must identify the exact source commit")
    version = alpha_version(tag)
    wheels = list(output.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected exactly one core wheel")
    with ZipFile(wheels[0]) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("Expected one wheel distribution")
        metadata = BytesParser().parsebytes(archive.read(names[0]))
    if metadata["Name"] != "agentflow-backend" or metadata["Version"] != version:
        raise ValueError("Wheel identity must match the alpha tag")
    files = [wheels[0], output / "core-requirements.txt"]
    manifest = {
        "schema_version": 1,
        "repository": "esconsulting-io/agentflow",
        "tag": tag,
        "version": version,
        "source_sha": source_sha,
        "files": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files},
    }
    if shared_head_sha is not None:
        manifest["source_ref"] = "refs/heads/alpha/shared"
        manifest["shared_head_sha"] = shared_head_sha
    (output / "core-release.json").write_text(json.dumps(manifest, indent=2) + "\n")


def build(tag: str, commit: str, output: Path, *, shared_release: bool = False) -> None:
    source_sha = resolve_commit(commit)
    if shared_release:
        verify_shared_head(source_sha)
    build_wheel(alpha_version(tag), base=alpha_base(tag), source_sha=source_sha, output=output)
    if shared_release:
        verify_shared_head(source_sha)
    write_release_manifest(
        output.resolve(), tag=tag, source_sha=source_sha, shared_head_sha=source_sha if shared_release else None
    )


def resolve_commit(commit: str) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=REPOSITORY, text=True
    ).strip()


def build_wheel(version: str, *, base: str, source_sha: str, output: Path) -> None:
    """Build the wheel and dependency snapshot for `version` from a clean archive of `source_sha`."""
    repository = REPOSITORY
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("The release output directory must be empty; existing artifacts are never replaced")
    with tempfile.TemporaryDirectory(prefix="agentflow-alpha-") as temporary:
        root = Path(temporary)
        archive_path = root / "source.tar"
        subprocess.run(["git", "archive", "--output", str(archive_path), source_sha], cwd=repository, check=True)
        source = root / "source"
        source.mkdir()
        with tarfile.open(archive_path) as archive:
            archive.extractall(source, filter="data")
        # Export the tagged commit's lock before changing only its build version.
        subprocess.run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--extra",
                "brand",
                "--no-emit-project",
                "--no-hashes",
                "--output-file",
                str(output / "core-requirements.txt"),
            ],
            cwd=source,
            check=True,
        )
        manifest_path = source / "pyproject.toml"
        original = manifest_path.read_text()
        old_version = tomllib.loads(original)["project"]["version"]
        if old_version != base:
            raise ValueError(
                f"Version {version} does not match pyproject.toml version {old_version}; "
                "bump pyproject.toml in a PR before cutting a new base version"
            )
        original = original.replace(f'version = "{old_version}"', f'version = "{version}"', 1)
        if tomllib.loads(original)["project"]["version"] != version:
            raise ValueError("Could not set the build version")
        manifest_path.write_text(original)
        subprocess.run(["uv", "build", "--wheel", "--out-dir", str(output)], cwd=source, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--shared-release", action="store_true", help="Verify the live shared head and record its provenance"
    )
    args = parser.parse_args()
    build(args.tag, args.commit, args.output, shared_release=args.shared_release)
